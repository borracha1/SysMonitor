"""Unit and Tk integration tests for ip_report_ui.py (flags, columns filter, Firewall UI)."""
import configparser
from pathlib import Path
import tempfile
import tkinter as tk
import unittest

from firewall_manager import FirewallManager, RULE_PREFIX
from ip_enrichment import IpEnricher
from ip_history import IpConnectionsMonitor, IpHistoryStore, export_report_html
from ip_report_ui import (
    ALL_COLUMN_IDS,
    DEFAULT_VISIBLE_COLUMNS,
    IpReportWindow,
    compute_window_bounds,
    format_detail_sections,
    load_ip_report_columns,
    save_ip_report_columns,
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
                         'network-abuse@google.com', 'chrome.exe', '1.50 MB'):
            self.assertIn(expected, joined)
        self.assertEqual(remarks, 'Google network')
        self.assertEqual(sources, 'rdns,ipwho.is,rdap')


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
                    finally:
                        ui.close()
                    self.assertIsNone(ui.window)
                    self.assertIsNone(ui._fw_dialog)
                finally:
                    store.close()
        finally:
            root.destroy()


if __name__ == '__main__':
    unittest.main()
