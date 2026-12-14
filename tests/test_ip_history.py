"""Unit and integration tests for ip_history.py (SQLite store, monitor, period math, CSV/HTML export)."""
import csv
from datetime import datetime
import os
from pathlib import Path
import tempfile
import unittest

from ip_history import (
    IpConnectionsMonitor,
    IpHistoryStore,
    classify_ip_scope,
    export_report_csv,
    export_report_html,
    format_bytes,
    format_duration,
    format_origin_short,
    format_rate_bps,
    merge_intervals,
    normalize_rate_unit,
    parse_period_input,
)


class PureIpHistoryHelpersTests(unittest.TestCase):
    def test_classify_scope_v4_and_v6(self):
        self.assertEqual(classify_ip_scope('127.0.0.1')[0], 'loopback')
        self.assertEqual(classify_ip_scope('::1')[0], 'loopback')
        self.assertEqual(classify_ip_scope('192.168.1.1')[0], 'private')
        self.assertEqual(classify_ip_scope('10.0.0.5')[0], 'private')
        self.assertEqual(classify_ip_scope('100.64.10.2')[0], 'cgnat')
        self.assertEqual(classify_ip_scope('fe80::1')[0], 'link_local')
        self.assertEqual(classify_ip_scope('fc00::1')[0], 'private')
        self.assertEqual(classify_ip_scope('8.8.8.8')[0], 'public')
        self.assertEqual(classify_ip_scope('2001:4860:4860::8888')[0], 'public')

    def test_merge_intervals_avoids_double_counting_overlapping_protocols(self):
        total, merged = merge_intervals([(100, 200), (150, 250), (400, 460)])
        self.assertAlmostEqual(total, 210.0)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0], (100.0, 250.0))
        self.assertEqual(merged[1], (400.0, 460.0))

    def test_parse_period_input_br_and_iso(self):
        ref = datetime(2026, 12, 9, 21, 30, 0).timestamp()
        ts1 = parse_period_input('09/12/2026 18:15', ref_now=ref)
        self.assertEqual(datetime.fromtimestamp(ts1), datetime(2026, 12, 9, 18, 15, 0))
        ts2 = parse_period_input('18:45', ref_now=ref)
        self.assertEqual(datetime.fromtimestamp(ts2), datetime(2026, 12, 9, 18, 45, 0))
        ts3 = parse_period_input('2026-12-09 20:00:30', ref_now=ref)
        self.assertEqual(datetime.fromtimestamp(ts3), datetime(2026, 12, 9, 20, 0, 30))
        with self.assertRaises(ValueError):
            parse_period_input('invalido', ref_now=ref)

    def test_bug_2026_12_14_parse_period_input_date_only_end_of_day(self):
        ref = datetime(2026, 12, 14, 9, 0, 0).timestamp()
        start_ts = parse_period_input('13/12/2026', ref_now=ref)
        end_ts = parse_period_input('13/12/2026', ref_now=ref, end_of_day=True)
        self.assertEqual(datetime.fromtimestamp(start_ts), datetime(2026, 12, 13, 0, 0, 0))
        self.assertEqual(datetime.fromtimestamp(end_ts), datetime(2026, 12, 13, 23, 59, 59))
        # ISO date-only also expands to 23:59:59 when end_of_day=True
        end_iso = parse_period_input('2026-12-13', ref_now=ref, end_of_day=True)
        self.assertEqual(datetime.fromtimestamp(end_iso), datetime(2026, 12, 13, 23, 59, 59))
        # Explicit time is preserved even with end_of_day=True
        end_explicit = parse_period_input('13/12/2026 15:30', ref_now=ref, end_of_day=True)
        self.assertEqual(datetime.fromtimestamp(end_explicit), datetime(2026, 12, 13, 15, 30, 0))

    def test_formatters(self):
        self.assertEqual(format_bytes(500), '500 B')
        self.assertEqual(format_bytes(2048), '2.0 KB')
        self.assertEqual(format_bytes(5 * 1024 * 1024), '5.00 MB')
        self.assertEqual(format_duration(45), '45s')
        self.assertEqual(format_duration(125), '2m 05s')
        self.assertEqual(format_duration(3720), '1h 02m')
        self.assertIn('Google LLC', format_origin_short({
            'scope': 'public', 'org': 'Google LLC', 'city': 'São Paulo', 'region': 'SP', 'country_code': 'BR',
        }))

    def test_format_rate_bytes_vs_bits_per_second(self):
        self.assertEqual(normalize_rate_unit(None), 'B/s')
        self.assertEqual(normalize_rate_unit('B/s'), 'B/s')
        self.assertEqual(normalize_rate_unit('bps'), 'bps')
        self.assertEqual(normalize_rate_unit('BPS'), 'bps')

        self.assertEqual(format_rate_bps(None, 'B/s'), '--')
        self.assertEqual(format_rate_bps(None, 'bps'), '--')
        self.assertEqual(format_rate_bps(0, 'B/s'), '0 B/s')
        self.assertEqual(format_rate_bps(0, 'bps'), '0 bps')
        self.assertEqual(format_rate_bps(100, 'B/s'), '100 B/s')
        self.assertEqual(format_rate_bps(100, 'bps'), '800 bps')
        self.assertEqual(format_rate_bps(2048, 'B/s'), '2.0 KB/s')
        self.assertEqual(format_rate_bps(2048, 'bps'), '16.4 Kbps')
        self.assertEqual(format_rate_bps(1_250_000, 'bps'), '10.00 Mbps')
        self.assertEqual(format_rate_bps(250_000_000, 'bps'), '2.00 Gbps')


class IpMonitorAndStoreTests(unittest.TestCase):
    def test_records_traffic_deltas_sessions_and_period_clamping(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'ip-historico.db'
            store = IpHistoryStore(db)
            wall = [1700000100.0]
            mono = [100.0]

            tcp_state = [{
                '142.250.219.14': {
                    'family': 'ipv4', 'conn_count': 2, 'ports': {443},
                    'local_ports': {51000, 51001}, 'procs': {'chrome.exe'},
                },
                '127.0.0.1': {
                    'family': 'ipv4', 'conn_count': 1, 'ports': {8085},
                    'local_ports': {51002}, 'procs': {'SysMonitor.exe'},
                },
            }]
            etw_state = [{
                'ok': True,
                'boot_id': 'b1',
                'entries': [
                    {'ip': '142.250.219.14', 'family': 'ipv4', 'proto': 'tcp',
                     'rx_total': 10000, 'tx_total': 2000, 'rx_bps': 5000.0, 'tx_bps': 1000.0,
                     'procs': ['chrome.exe'], 'ports': [443], 'last_ts': 1700000100.0},
                    {'ip': '2606:4700:4700::1111', 'family': 'ipv6', 'proto': 'udp',
                     'rx_total': 4000, 'tx_total': 1000, 'rx_bps': 2000.0, 'tx_bps': 500.0,
                     'procs': ['chrome.exe'], 'ports': [443], 'last_ts': 1700000100.0},
                ],
            }]

            discovered = []
            mon = IpConnectionsMonitor(
                store,
                tcp_reader=lambda: tcp_state[0],
                etw_fetcher=lambda: etw_state[0],
                on_new_ip=lambda ip, fam: discovered.append((ip, fam)),
                wall_clock=lambda: wall[0],
                mono_clock=lambda: mono[0],
            )
            # Tick 1 at t=100
            mon.poll_once()
            self.assertTrue(mon.etw_available)
            self.assertIn(('142.250.219.14', 'ipv4'), discovered)
            self.assertIn(('2606:4700:4700::1111', 'ipv6'), discovered)

            # Tick 2 at t=130 (+30s): additional bytes on both v4 TCP and v6 UDP
            wall[0] += 30.0
            mono[0] += 30.0
            etw_state[0] = {
                'ok': True,
                'boot_id': 'b1',
                'entries': [
                    {'ip': '142.250.219.14', 'family': 'ipv4', 'proto': 'tcp',
                     'rx_total': 25000, 'tx_total': 5000, 'rx_bps': 500.0, 'tx_bps': 100.0,
                     'procs': ['chrome.exe'], 'ports': [443], 'last_ts': wall[0]},
                    {'ip': '2606:4700:4700::1111', 'family': 'ipv6', 'proto': 'udp',
                     'rx_total': 9000, 'tx_total': 2500, 'rx_bps': 166.0, 'tx_bps': 50.0,
                     'procs': ['chrome.exe'], 'ports': [443], 'last_ts': wall[0]},
                ],
            }
            mon.poll_once()

            # Enrich info in DB to test search & export
            store.upsert_ip_info({
                'ip': '142.250.219.14', 'family': 'ipv4', 'scope': 'public',
                'scope_label': 'Público (Internet)', 'org': 'Google LLC', 'isp': 'Google LLC',
                'asn': 'AS15169', 'city': 'São Paulo', 'region': 'SP', 'country': 'Brazil',
                'country_code': 'BR', 'cidr': '142.250.0.0/15', 'rir': 'ARIN',
                'abuse_email': 'network-abuse@google.com', 'status': 'complete', 'updated_ts': wall[0],
            })

            # Full period query (default scope excludes loopback 127.0.0.1)
            rep = mon.query_report(start_ts=1700000000.0, end_ts=wall[0], now=wall[0])
            ips = [r['ip'] for r in rep['rows']]
            self.assertEqual(set(ips), {'142.250.219.14', '2606:4700:4700::1111'})
            self.assertNotIn('127.0.0.1', ips)

            v4_row = next(r for r in rep['rows'] if r['ip'] == '142.250.219.14')
            self.assertEqual(v4_row['rx_bytes'], 25000)
            self.assertEqual(v4_row['tx_bytes'], 5000)
            self.assertEqual(v4_row['total_bytes'], 30000)
            self.assertAlmostEqual(v4_row['connected_s'], 30.0)
            self.assertEqual(v4_row['session_count'], 1)
            self.assertTrue(v4_row['active'])

            # Clamped sub-period [t+10, t+25] -> exactly 15s duration!
            rep_sub = mon.query_report(start_ts=1700000110.0, end_ts=1700000125.0, now=wall[0])
            v4_sub = next(r for r in rep_sub['rows'] if r['ip'] == '142.250.219.14')
            self.assertAlmostEqual(v4_sub['connected_s'], 15.0)

            # Filter by family=ipv6 and proto=udp
            rep_v6 = mon.query_report(start_ts=1700000000.0, end_ts=wall[0], family='ipv6', proto='udp', now=wall[0])
            self.assertEqual([r['ip'] for r in rep_v6['rows']], ['2606:4700:4700::1111'])

            # Search by org/city
            rep_search = mon.query_report(start_ts=1700000000.0, end_ts=wall[0], search='são paulo', now=wall[0])
            self.assertEqual([r['ip'] for r in rep_search['rows']], ['142.250.219.14'])

            # Export CSV & HTML and verify content and HTML escaping
            csv_path = Path(tmp) / 'relatorio.csv'
            html_path = Path(tmp) / 'relatorio.html'
            export_report_csv(csv_path, rep)
            export_report_html(html_path, rep, period_label='Teste 1 h')

            with open(csv_path, 'r', encoding='utf-8-sig', newline='') as fh:
                csv_rows = list(csv.DictReader(fh))
            self.assertEqual(len(csv_rows), 2)
            g_csv = next(r for r in csv_rows if r['IP'] == '142.250.219.14')
            self.assertEqual(g_csv['ASN'], 'AS15169')
            self.assertEqual(g_csv['Total_Bytes'], '30000')
            self.assertEqual(g_csv['Abuse_Email'], 'network-abuse@google.com')

            html_text = html_path.read_text(encoding='utf-8')
            self.assertIn('142.250.219.14', html_text)
            self.assertIn('2606:4700:4700::1111', html_text)
            self.assertIn('Google LLC', html_text)
            self.assertIn('142.250.0.0/15', html_text)

            # Disconnect and verify session closes after grace period
            wall[0] += 20.0
            mono[0] += 20.0
            tcp_state[0] = {}
            etw_state[0] = {'ok': True, 'boot_id': 'b1', 'entries': []}
            mon.poll_once()
            rep_after = mon.query_report(start_ts=1700000000.0, end_ts=wall[0], live_only=True, now=wall[0])
            self.assertEqual(rep_after['rows'], [])

            store.close()


if __name__ == '__main__':
    unittest.main()
