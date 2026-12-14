"""Unit and Tk integration tests for ip_report_ui.py (flags, columns filter, Firewall UI)."""
import configparser
from pathlib import Path
import tempfile
import tkinter as tk
import unittest

from firewall_manager import FirewallManager, RULE_PREFIX
from ip_enrichment import IpEnricher
from ip_history import IpConnectionsMonitor, IpHistoryStore, export_report_csv, export_report_html
from ip_reputation import IpReputationChecker
from ip_report_ui import (
    ALL_COLUMN_IDS,
    DEFAULT_COLUMN_WIDTHS,
    DEFAULT_DETAIL_RATIOS,
    DEFAULT_VISIBLE_COLUMNS,
    IpReportWindow,
    compute_window_bounds,
    format_detail_sections,
    load_ip_report_column_widths,
    load_ip_report_columns,
    load_ip_report_detail_ratios,
    load_ip_report_details_height,
    load_ip_report_rate_unit,
    save_ip_report_column_widths,
    save_ip_report_columns,
    save_ip_report_detail_ratios,
    save_ip_report_details_height,
    save_ip_report_rate_unit,
    validate_detail_ratios,
    validate_details_height,
    validate_visible_columns,
)


class PureUiHelpersTests(unittest.TestCase):
    def test_compute_window_bounds(self):
        s, e, live, lbl = compute_window_bounds('live', now=10000.0)
        self.assertTrue(live)
        self.assertEqual(s, 6400.0)
        self.assertIsNone(e)
        self.assertIn('ativas', lbl.lower())

        s2, e2, live2, _ = compute_window_bounds('24h', now=100000.0)
        self.assertFalse(live2)
        self.assertEqual(s2, 100000.0 - 86400)

        s3, e3, live3, lbl3 = compute_window_bounds('custom', custom_start=5000.0, custom_end=6000.0, now=10000.0)
        self.assertFalse(live3)
        self.assertEqual((s3, e3), (5000.0, 6000.0))
        self.assertIn('até', lbl3)

    def test_column_validation_and_config_persistence(self):
        self.assertEqual(validate_visible_columns(''), DEFAULT_VISIBLE_COLUMNS)
        self.assertEqual(validate_visible_columns(['invalid_col']), DEFAULT_VISIBLE_COLUMNS)
        self.assertEqual(validate_visible_columns(['total', 'ip', 'country']), ('country', 'ip', 'total'))

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / 'config.ini'
            cfg = configparser.ConfigParser()
            self.assertEqual(load_ip_report_columns(cfg), DEFAULT_VISIBLE_COLUMNS)

            saved = save_ip_report_columns(cfg_path, cfg, ['country', 'ip', 'ports', 'asn', 'total'])
            self.assertEqual(saved, ('country', 'ip', 'ports', 'asn', 'total'))

            reloaded = configparser.ConfigParser()
            reloaded.read(cfg_path, encoding='utf-8')
            self.assertEqual(load_ip_report_columns(reloaded), ('country', 'ip', 'ports', 'asn', 'total'))

    def test_rate_unit_and_section_sizes_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / 'config.ini'
            cfg = configparser.ConfigParser()
            self.assertEqual(load_ip_report_rate_unit(cfg), 'B/s')
            self.assertEqual(load_ip_report_column_widths(cfg), {})
            self.assertIsNone(load_ip_report_details_height(cfg))
            self.assertEqual(load_ip_report_detail_ratios(cfg), DEFAULT_DETAIL_RATIOS)

            self.assertEqual(save_ip_report_rate_unit(cfg_path, cfg, 'bps'), 'bps')
            self.assertEqual(save_ip_report_column_widths(cfg_path, cfg, {'ip': 210, 'origin': 380, 'bogus': 99}),
                             {'ip': 210, 'origin': 380})
            self.assertEqual(save_ip_report_details_height(cfg_path, cfg, 240), 240)
            self.assertEqual(save_ip_report_detail_ratios(cfg_path, cfg, (0.25, 0.72)), (0.25, 0.72))

            reloaded = configparser.ConfigParser()
            reloaded.read(cfg_path, encoding='utf-8')
            self.assertEqual(load_ip_report_rate_unit(reloaded), 'bps')
            self.assertEqual(load_ip_report_column_widths(reloaded), {'ip': 210, 'origin': 380})
            self.assertEqual(load_ip_report_details_height(reloaded), 240)
            self.assertEqual(load_ip_report_detail_ratios(reloaded), (0.25, 0.72))

        self.assertEqual(validate_details_height(10), 72)
        self.assertEqual(validate_details_height(9999), 560)
        self.assertIsNone(validate_details_height('abc'))
        self.assertEqual(validate_detail_ratios('0.01,0.99'), (0.12, 0.88))
        self.assertEqual(validate_detail_ratios('0.50,0.52'), (0.5, 0.62))
        self.assertEqual(validate_detail_ratios('invalido'), DEFAULT_DETAIL_RATIOS)

    def test_format_detail_sections_includes_all_rich_fields(self):
        row = {
            'ip': '142.250.219.14', 'family': 'ipv4', 'scope': 'public', 'scope_label': 'Público (Internet)',
            'active': True, 'tcp_conns': 3, 'protos': ['tcp', 'udp'], 'procs': ['chrome.exe'],
            'ports': ['443'], 'local_ports': [55000],
            'live_rx_bps': 10240.0, 'live_tx_bps': 2048.0,
            'rx_bytes': 1048576, 'tx_bytes': 524288, 'total_bytes': 1572864,
            'connected_s': 3600.0, 'current_session_s': 600.0, 'session_count': 2,
            'first_seen': 1700000000.0, 'last_seen': 1700003600.0,
            'info': {
                'ptr': 'gru06s72-in-f14.1e100.net', 'country': 'Brazil', 'country_code': 'BR',
                'continent': 'South America', 'region': 'SP', 'city': 'São Paulo', 'postal': '01000',
                'latitude': -23.5505, 'longitude': -46.6333, 'timezone': 'America/Sao_Paulo',
                'asn': 'AS15169', 'org': 'Google LLC', 'isp': 'Google LLC', 'domain': 'google.com',
                'conn_type': 'Corporate', 'cidr': '142.250.0.0/15', 'net_name': 'GOOGLE', 'rir': 'ARIN',
                'abuse_email': 'network-abuse@google.com', 'rdap_registered': '2012-05-24',
                'rdap_changed': '2021-01-11', 'rdap_remarks': 'Google network', 'sources': 'rdns,ipwho.is,rdap',
            },
        }
        left, mid, right, remarks, sources = format_detail_sections(row)
        joined = '\n'.join(f'{k}:{v}' for sec in (left, mid, right) for k, v in sec)
        for expected in ('1e100.net', 'São Paulo', 'AS15169', '142.250.0.0/15',
                         'network-abuse@google.com', 'chrome.exe', '1.50 MB', '10.0 KB/s'):
            self.assertIn(expected, joined)
        self.assertEqual(remarks, 'Google network')
        self.assertEqual(sources, 'rdns,ipwho.is,rdap')

        _, _, right_bps, _, _ = format_detail_sections(row, rate_unit='bps')
        joined_bps = '\n'.join(f'{k}:{v}' for k, v in right_bps)
        self.assertIn('81.9 Kbps', joined_bps)
        self.assertIn('16.4 Kbps', joined_bps)


class IpReportWindowTkTests(unittest.TestCase):
    def test_show_render_flags_columns_firewall_and_html_export(self):
        root = tk.Tk()
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = IpHistoryStore(Path(tmp) / 'ip.db')
                try:
                    cfg_path = Path(tmp) / 'config.ini'
                    cfg = configparser.ConfigParser()
                    wall = 1765315200.0  # 2025-12-09
                    mon = IpConnectionsMonitor(
                        store,
                        tcp_reader=lambda: {
                            '8.8.8.8': {
                                'family': 'ipv4', 'conn_count': 1, 'ports': {443},
                                'local_ports': {50000}, 'procs': {'chrome.exe'},
                                'proc_paths': {'chrome.exe': r'C:\Program Files\Google\Chrome\Application\chrome.exe'},
                            },
                            '2001:4860:4860::8888': {
                                'family': 'ipv6', 'conn_count': 1, 'ports': {443},
                                'local_ports': {50001}, 'procs': {'firefox.exe'},
                                'proc_paths': {'firefox.exe': r'C:\Program Files\Mozilla Firefox\firefox.exe'},
                            },
                        },
                        etw_fetcher=lambda: {'ok': True, 'boot_id': 'b1', 'entries': [
                            {'ip': '8.8.8.8', 'family': 'ipv4', 'proto': 'tcp', 'rx_total': 50000, 'tx_total': 10000,
                             'rx_bps': 5000.0, 'tx_bps': 1000.0, 'procs': ['chrome.exe'], 'ports': [443], 'last_ts': wall},
                        ]},
                        wall_clock=lambda: wall,
                        mono_clock=lambda: 100.0,
                    )
                    mon.poll_once()
                    store.upsert_ip_info({'ip': '8.8.8.8', 'family': 'ipv4', 'country_code': 'US', 'country': 'United States', 'status': 'complete'})
                    store.upsert_ip_info({'ip': '2001:4860:4860::8888', 'family': 'ipv6', 'country_code': 'BR', 'country': 'Brazil', 'status': 'complete'})

                    fake_rules = [{
                        'id': 'ip:8.8.8.8', 'kind': 'ip', 'target': '8.8.8.8', 'display': '8.8.8.8',
                        'enabled': True, 'out_enabled': True, 'in_enabled': True,
                        'rule_names': [f'{RULE_PREFIX}IP 8.8.8.8 [OUT]', f'{RULE_PREFIX}IP 8.8.8.8 [IN]'],
                        'description': 'sysmonitor|v=1|kind=ip|target=8.8.8.8',
                    }]
                    fw = FirewallManager(
                        helper_post=lambda *_a, **_k: (False, {'ok': False}),
                        uac_apply=lambda *_a, **_k: {'ok': True},
                        rule_lister=lambda: list(fake_rules),
                    )
                    fw.refresh()

                    enricher = IpEnricher(store, http_get_json=lambda u: {}, rdns_lookup=lambda ip: '')
                    enricher.set_paused(True)

                    ui = IpReportWindow(
                        root, mon, enricher=enricher, work_area=lambda: (0, 0, 1920, 1080),
                        scale_fn=lambda: 100, clock=lambda: wall,
                        firewall=fw, config=cfg, config_path=cfg_path,
                    )
                    try:
                        ui.show()
                        root.update_idletasks()
                        self.assertIsNotNone(ui.window)
                        self.assertEqual(set(ui._tree.get_children('')), {'8.8.8.8', '2001:4860:4860::8888'})

                        # Verify country flag column (#0) text and image populated
                        item_us = ui._tree.item('8.8.8.8')
                        self.assertIn('US', item_us['text'])
                        self.assertTrue(bool(item_us['image']))
                        self.assertEqual(item_us['values'][1], '⛔ IP')
                        self.assertTrue(any('blocked' in t for t in item_us['tags']))

                        # Verify process path flowed into row
                        self.assertIn('chrome.exe', ui._rows_by_ip['8.8.8.8']['proc_paths'])

                        # Verify details card shows flag and firewall action button state
                        ui._tree.selection_set('8.8.8.8')
                        ui._on_row_select()
                        self.assertIn('8.8.8.8', ui._detail_title.cget('text'))
                        self.assertTrue(bool(ui._detail_flag_lbl.cget('image')))
                        self.assertIn('Desabilitar IP', ui._btn_fw_ip.cget('text'))

                        def _show_tokens(tree):
                            val = tree.cget('show')
                            return val.split() if isinstance(val, str) else [str(x) for x in val]

                        # Verify column filter hides country (#0) and persists to config.ini
                        ui.set_visible_columns(['ip', 'firewall', 'ports', 'total'])
                        self.assertEqual(_show_tokens(ui._tree), ['headings'])
                        self.assertEqual(tuple(str(x) for x in ui._tree.cget('displaycolumns')), ('ip', 'firewall', 'ports', 'total'))
                        reloaded = configparser.ConfigParser()
                        reloaded.read(cfg_path, encoding='utf-8')
                        self.assertEqual(load_ip_report_columns(reloaded), ('ip', 'firewall', 'ports', 'total'))

                        # Verify showing all columns brings back #0 tree flag column
                        ui.set_visible_columns(ALL_COLUMN_IDS)
                        self.assertEqual(_show_tokens(ui._tree), ['tree', 'headings'])

                        # Verify Firewall filter shows only blocked rows
                        ui._state_var.set('Bloqueados (Firewall)')
                        ui._on_filter_change()
                        self.assertEqual(list(ui._tree.get_children('')), ['8.8.8.8'])

                        # Reset filters & test Firewall Manager dialog
                        ui._reset_filters()
                        ui._open_fw_manager_dialog()
                        root.update_idletasks()
                        self.assertIsNotNone(ui._fw_dialog)
                        self.assertEqual(list(ui._fw_dialog_tree.get_children('')), ['ip:8.8.8.8'])

                        # Verify HTML export includes inline PNG country flags
                        html_path = Path(tmp) / 'report.html'
                        export_report_html(html_path, ui._last_report, period_label='Teste')
                        html_txt = html_path.read_text(encoding='utf-8')
                        self.assertIn('data:image/png;base64,', html_txt)

                        # Invalid custom period shows inline error without crashing
                        ui._from_var.set('data-invalida')
                        ui._to_var.set('')
                        ui._apply_custom_period()
                        self.assertNotEqual(ui._period_err_lbl.cget('text'), '')

                        # -- Speed unit toggle (B/s <-> bps) across summary, table, details & HTML --
                        self.assertEqual(ui._rate_unit, 'B/s')
                        self.assertIn('B/s', ui._tree.heading('live', 'text'))
                        self.assertIn('KB/s', ui._summary_lbl.cget('text'))
                        self.assertEqual(ui._tree.set('2001:4860:4860::8888', 'live'), '0 B/s')

                        ui.set_rate_unit('bps')
                        self.assertEqual(ui._rate_unit, 'bps')
                        self.assertIn('(bps)', ui._tree.heading('live', 'text'))
                        # 5000 B/s = 40.0 Kbps, 1000 B/s = 8.0 Kbps
                        self.assertIn('40.0 Kbps', ui._summary_lbl.cget('text'))
                        self.assertIn('8.0 Kbps', ui._summary_lbl.cget('text'))
                        self.assertEqual(ui._tree.set('8.8.8.8', 'live'), '↓40.0 Kbps ↑8.0 Kbps')
                        self.assertEqual(ui._tree.set('2001:4860:4860::8888', 'live'), '0 bps')
                        self.assertIn('40.0 Kbps', ui._detail_cols[2].cget('text'))

                        html_bps = Path(tmp) / 'report_bps.html'
                        export_report_html(html_bps, ui._last_report, period_label='Teste', rate_unit=ui._rate_unit)
                        self.assertIn('40.0 Kbps', html_bps.read_text(encoding='utf-8'))

                        # -- Resizing table columns & horizontal/vertical section panes --
                        ui.window.deiconify()
                        root.update()
                        ui._tree.column('origin', width=340)
                        ui._on_tree_button_release()
                        ui._h_paned.sash_place(0, 260, 0)
                        ui._h_paned.sash_place(1, 740, 0)
                        ui._on_h_sash_release()
                        ui._v_paned.sash_place(0, 0, 320)
                        ui._on_v_sash_release()
                        root.update()

                        reloaded2 = configparser.ConfigParser()
                        reloaded2.read(cfg_path, encoding='utf-8')
                        self.assertEqual(load_ip_report_rate_unit(reloaded2), 'bps')
                        self.assertEqual(load_ip_report_column_widths(reloaded2).get('origin'), 340)
                        self.assertIsNotNone(load_ip_report_details_height(reloaded2))
                        r1, r2 = load_ip_report_detail_ratios(reloaded2)
                        self.assertLess(r1, 0.30)
                        self.assertGreater(r2, 0.60)

                        # Reset restores default column width and section ratios
                        ui.reset_section_sizes()
                        self.assertEqual(int(ui._tree.column('origin', 'width')), DEFAULT_COLUMN_WIDTHS['origin'])
                        self.assertEqual(ui._detail_ratios, DEFAULT_DETAIL_RATIOS)
                    finally:
                        ui.close()
                    self.assertIsNone(ui.window)
                    self.assertIsNone(ui._fw_dialog)
                finally:
                    store.close()
        finally:
            root.destroy()

    def test_bug_2026_12_14_state_filter_all_includes_active_history_and_blocked(self):
        """Regression test: Estado='Todos' must show active + history + Firewall-blocked IPs,
        and custom date-only 'Até' must cover until 23:59:59 of that day."""
        from datetime import datetime as _dt
        root = tk.Tk()
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = IpHistoryStore(Path(tmp) / 'ip.db')
                try:
                    # 13/12/2026 14:00:00 -> historical closed session
                    hist_ts = _dt(2026, 12, 13, 14, 0, 0).timestamp()
                    # 14/12/2026 09:00:00 -> current wall clock
                    wall = _dt(2026, 12, 14, 9, 0, 0).timestamp()

                    # Closed historical IP on 13/12/2026 14:00 (not active now)
                    sid = store.start_session('1.1.1.1', 'ipv4', 'tcp', hist_ts, procs={'oldapp.exe'}, ports={443})
                    store.update_sessions([(sid, hist_ts + 120.0, 0, {'oldapp.exe'}, {443})])
                    store.upsert_buckets([(int(hist_ts // 60) * 60, '1.1.1.1', 'ipv4', 'tcp', 4096, 1024, {'oldapp.exe'}, {443})])
                    store.upsert_ip_info({'ip': '1.1.1.1', 'family': 'ipv4', 'scope': 'public', 'country_code': 'US', 'org': 'Cloudflare', 'status': 'complete'})

                    # Active IP right now (14/12/2026 09:00)
                    mon = IpConnectionsMonitor(
                        store,
                        tcp_reader=lambda: {
                            '8.8.8.8': {
                                'family': 'ipv4', 'conn_count': 1, 'ports': {443},
                                'local_ports': {50000}, 'procs': {'chrome.exe'},
                                'proc_paths': {},
                            },
                        },
                        etw_fetcher=lambda: {'ok': False},
                        wall_clock=lambda: wall,
                        mono_clock=lambda: 100.0,
                    )
                    mon.poll_once()
                    store.upsert_ip_info({'ip': '8.8.8.8', 'family': 'ipv4', 'scope': 'public', 'country_code': 'US', 'org': 'Google LLC', 'status': 'complete'})

                    # Firewall-blocked IP with ZERO sessions/traffic in the DB
                    store.upsert_ip_info({'ip': '203.0.113.99', 'family': 'ipv4', 'scope': 'public', 'country_code': 'RU', 'org': 'BadHost', 'status': 'complete'})
                    fake_rules = [{
                        'id': 'ip:203.0.113.99', 'kind': 'ip', 'target': '203.0.113.99', 'display': '203.0.113.99',
                        'enabled': True, 'out_enabled': True, 'in_enabled': True,
                        'rule_names': [f'{RULE_PREFIX}IP 203.0.113.99 [OUT]', f'{RULE_PREFIX}IP 203.0.113.99 [IN]'],
                        'description': 'SysMonitor block IP 203.0.113.99',
                    }]
                    fw = FirewallManager(
                        helper_post=lambda *_a, **_k: (False, {'ok': False}),
                        uac_apply=lambda *_a, **_k: {'ok': True},
                        rule_lister=lambda: list(fake_rules),
                    )
                    fw.refresh()

                    enricher = IpEnricher(store, http_get_json=lambda u: {}, rdns_lookup=lambda ip: '')
                    enricher.set_paused(True)
                    ui = IpReportWindow(
                        root, mon, enricher=enricher, work_area=lambda: (0, 0, 1920, 1080),
                        scale_fn=lambda: 100, clock=lambda: wall, firewall=fw,
                    )
                    try:
                        ui.show()
                        root.update_idletasks()
                        # Initial preset 'Agora' must be honest about state ('Ativas agora') and show active IP
                        self.assertEqual(ui._state_filter, 'active')
                        self.assertEqual(ui._state_var.get(), 'Ativas agora')
                        self.assertEqual(set(ui._tree.get_children('')), {'8.8.8.8'})

                        # Choosing Estado='Todos' must include active + history + Firewall-blocked IPs!
                        ui._state_var.set('Todos')
                        ui._on_filter_change()
                        self.assertEqual(set(ui._tree.get_children('')), {'8.8.8.8', '1.1.1.1', '203.0.113.99'})
                        self.assertEqual(ui._last_report['summary']['total_ips'], 3)
                        self.assertEqual(ui._last_report['summary']['active_ips'], 1)

                        # Choosing 'Só histórico' even right after 'Agora' must return historical IP (not empty!)
                        ui._select_preset('live')
                        ui._state_var.set('Só histórico')
                        ui._on_filter_change()
                        self.assertEqual(set(ui._tree.get_children('')), {'1.1.1.1'})
                        self.assertEqual(ui._last_report['summary']['total_ips'], 1)
                        self.assertEqual(ui._last_report['summary']['active_ips'], 0)

                        # Choosing 'Bloqueados (Firewall)' must show blocked IP even with 0 traffic in DB
                        ui._select_preset('live')
                        ui._state_var.set('Bloqueados (Firewall)')
                        ui._on_filter_change()
                        self.assertEqual(set(ui._tree.get_children('')), {'203.0.113.99'})

                        # Custom period with date-only 'Até: 13/12/2026' must cover 00:00:00..23:59:59
                        ui._state_var.set('Todos')
                        ui._on_filter_change()
                        ui._from_var.set('13/12/2026')
                        ui._to_var.set('13/12/2026')
                        ui._apply_custom_period()
                        self.assertIn('23:59:59', ui._last_period_label)
                        self.assertIn('1.1.1.1', set(ui._tree.get_children('')))
                        self.assertIn('203.0.113.99', set(ui._tree.get_children('')))
                    finally:
                        ui.close()
                finally:
                    store.close()
        finally:
            root.destroy()

    def test_suspicious_ips_column_filter_dialog_and_export(self):
        root = tk.Tk()
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = IpHistoryStore(Path(tmp) / 'ip.db')
                try:
                    wall = 1765315200.0
                    mon = IpConnectionsMonitor(
                        store,
                        tcp_reader=lambda: {
                            '8.8.8.8': {
                                'family': 'ipv4', 'conn_count': 1, 'ports': {443},
                                'local_ports': {50000}, 'procs': {'chrome.exe'}, 'proc_paths': {},
                            },
                            '198.51.100.50': {
                                'family': 'ipv4', 'conn_count': 1, 'ports': {4444},
                                'local_ports': {50001}, 'procs': {'dropper.exe'},
                                'proc_paths': {'dropper.exe': r'C:\Users\mateu\AppData\Local\Temp\dropper.exe'},
                            },
                        },
                        etw_fetcher=lambda: {'ok': False},
                        wall_clock=lambda: wall,
                        mono_clock=lambda: 100.0,
                    )
                    mon.poll_once()
                    store.upsert_ip_info({'ip': '8.8.8.8', 'family': 'ipv4', 'scope': 'public', 'country_code': 'US', 'org': 'Google LLC', 'status': 'complete'})
                    store.upsert_ip_info({'ip': '198.51.100.50', 'family': 'ipv4', 'scope': 'public', 'country_code': 'NL', 'org': 'BulletHost', 'status': 'complete'})

                    # Populate local reputation checker without hitting network
                    def _fake_fetch(url, timeout=8.0):
                        if 'feodotracker' in url:
                            return '198.51.100.50\n'
                        return ''
                    rep = IpReputationChecker(cache_path=Path(tmp) / 'rep.json', http_get_text=_fake_fetch, wall_clock=lambda: wall)
                    rep.refresh_sync()

                    enricher = IpEnricher(store, http_get_json=lambda u: {}, rdns_lookup=lambda ip: '')
                    enricher.set_paused(True)
                    fw = FirewallManager(rule_lister=lambda: [])
                    fw.refresh()

                    ui = IpReportWindow(
                        root, mon, enricher=enricher, work_area=lambda: (0, 0, 1920, 1080),
                        scale_fn=lambda: 100, clock=lambda: wall, firewall=fw, reputation=rep,
                    )
                    try:
                        ui.show()
                        root.update_idletasks()
                        self.assertIn('Suspeitos (1)', ui._susp_btn.cget('text'))
                        self.assertIn('Crítico', ui._tree.set('198.51.100.50', 'risk'))
                        self.assertEqual(ui._tree.set('8.8.8.8', 'risk'), '✓ OK')

                        # Filter by Estado = Suspeitos / Reputação
                        ui._state_var.set('Suspeitos / Reputação')
                        ui._on_filter_change()
                        self.assertEqual(list(ui._tree.get_children('')), ['198.51.100.50'])

                        # Open dedicated Suspicious IPs dialog
                        ui._open_suspicious_dialog()
                        root.update_idletasks()
                        self.assertIsNotNone(ui._susp_dialog)
                        self.assertEqual(list(ui._susp_dialog_tree.get_children('')), ['198.51.100.50'])
                        reasons_cell = ui._susp_dialog_tree.set('198.51.100.50', 'reasons')
                        self.assertIn('Feodo', reasons_cell)
                        self.assertIn('4444', reasons_cell)

                        # Focus main table from dialog
                        ui._susp_dialog_tree.selection_set('198.51.100.50')
                        ui._susp_dialog_focus_main()
                        self.assertEqual(ui._selected_ip, '198.51.100.50')
                        self.assertIn('Crítico', ui._detail_title.cget('text'))

                        # CSV & HTML include risk info
                        csv_p = Path(tmp) / 'susp.csv'
                        html_p = Path(tmp) / 'susp.html'
                        export_report_csv(csv_p, ui._last_report)
                        export_report_html(html_p, ui._last_report, period_label='Teste')
                        self.assertIn('Risco_Reputacao', csv_p.read_text(encoding='utf-8-sig'))
                        self.assertIn('Feodo', html_p.read_text(encoding='utf-8'))
                    finally:
                        ui.close()
                    self.assertIsNone(ui._susp_dialog)
                finally:
                    store.close()
        finally:
            root.destroy()


if __name__ == '__main__':
    unittest.main()
