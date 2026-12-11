"""Unit tests for net_etw.py and the /net-ip endpoint of DiskEtwServer."""
import json
import socket
import struct
import unittest
import urllib.request

from disk_etw import DiskEtwServer
from net_etw import (
    OPCODE_CONNECT_V4,
    OPCODE_RECV_V4,
    OPCODE_RECV_V6,
    OPCODE_SEND_V4,
    OPCODE_SEND_V6,
    TCPIP_GUID_BYTES,
    UDPIP_GUID_BYTES,
    NetIpAggregator,
    normalize_ip,
    parse_net_etw_payload,
)


def _pack_v4_payload(pid, size, daddr, saddr, dport, sport):
    return (
        struct.pack('<II', pid, size)
        + socket.inet_pton(socket.AF_INET, daddr)
        + socket.inet_pton(socket.AF_INET, saddr)
        + struct.pack('>HH', dport, sport)
    )


def _pack_v6_payload(pid, size, daddr, saddr, dport, sport):
    return (
        struct.pack('<II', pid, size)
        + socket.inet_pton(socket.AF_INET6, daddr)
        + socket.inet_pton(socket.AF_INET6, saddr)
        + struct.pack('>HH', dport, sport)
    )


class NormalizeIpTests(unittest.TestCase):
    def test_ipv4_and_ipv6_canonical(self):
        self.assertEqual(normalize_ip('8.8.8.8'), ('8.8.8.8', 'ipv4'))
        self.assertEqual(normalize_ip('2001:4860:4860:0000:0000:0000:0000:8888'),
                         ('2001:4860:4860::8888', 'ipv6'))

    def test_unwraps_ipv4_mapped_ipv6(self):
        self.assertEqual(normalize_ip('::ffff:142.250.219.14'), ('142.250.219.14', 'ipv4'))

    def test_strips_scope_id_and_rejects_unspecified(self):
        self.assertEqual(normalize_ip('fe80::1%12'), ('fe80::1', 'ipv6'))
        self.assertEqual(normalize_ip('0.0.0.0'), (None, None))
        self.assertEqual(normalize_ip('::'), (None, None))
        self.assertEqual(normalize_ip('not-an-ip'), (None, None))


class ParseNetEtwPayloadTests(unittest.TestCase):
    def test_tcp_ipv4_send_and_recv(self):
        p_tx = _pack_v4_payload(1234, 4096, '142.250.219.14', '192.168.1.50', 443, 55123)
        ev = parse_net_etw_payload(TCPIP_GUID_BYTES, OPCODE_SEND_V4, 0, p_tx, local_ips={'192.168.1.50'})
        self.assertEqual(ev['ip'], '142.250.219.14')
        self.assertEqual(ev['family'], 'ipv4')
        self.assertEqual(ev['proto'], 'tcp')
        self.assertEqual(ev['direction'], 'tx')
        self.assertEqual(ev['size'], 4096)
        self.assertEqual(ev['pid'], 1234)
        self.assertEqual(ev['remote_port'], 443)

        # Defensive swap if daddr happens to be local on Recv
        p_rx = _pack_v4_payload(1234, 8192, '192.168.1.50', '1.1.1.1', 55123, 443)
        ev2 = parse_net_etw_payload(TCPIP_GUID_BYTES, OPCODE_RECV_V4, 0, p_rx, local_ips={'192.168.1.50'})
        self.assertEqual(ev2['ip'], '1.1.1.1')
        self.assertEqual(ev2['direction'], 'rx')
        self.assertEqual(ev2['remote_port'], 443)

    def test_udp_ipv6_send_and_recv(self):
        p = _pack_v6_payload(4321, 1350, '2606:4700:4700::1111', '2804:14c::10', 443, 60000)
        ev = parse_net_etw_payload(UDPIP_GUID_BYTES, OPCODE_RECV_V6, 0, p, local_ips={'2804:14c::10'})
        self.assertEqual(ev['ip'], '2606:4700:4700::1111')
        self.assertEqual(ev['family'], 'ipv6')
        self.assertEqual(ev['proto'], 'udp')
        self.assertEqual(ev['direction'], 'rx')
        self.assertEqual(ev['size'], 1350)
        self.assertEqual(ev['remote_port'], 443)

    def test_tcp_connect_and_short_payload_rejected(self):
        p = _pack_v4_payload(0, 0, '8.8.8.8', '192.168.1.50', 53, 50000)
        ev = parse_net_etw_payload(TCPIP_GUID_BYTES, OPCODE_CONNECT_V4, 999, p)
        self.assertEqual(ev['event'], 'connect')
        self.assertEqual(ev['pid'], 999)
        self.assertEqual(ev['size'], 0)
        self.assertIsNone(parse_net_etw_payload(TCPIP_GUID_BYTES, OPCODE_SEND_V6, 1, b'\x00' * 20))
        self.assertIsNone(parse_net_etw_payload(b'\x00' * 16, OPCODE_SEND_V4, 1, p))


class NetIpAggregatorTests(unittest.TestCase):
    def test_cumulative_totals_and_sliding_window_rates(self):
        now = [100.0]
        wall = [1700000000.0]
        agg = NetIpAggregator(
            window_s=2.0,
            name_resolver=lambda pid: {10: 'chrome.exe', 20: 'Discord.exe'}.get(pid, f'PID {pid}'),
            clock=lambda: now[0],
            wall_clock=lambda: wall[0],
        )
        agg.record('8.8.8.8', 'ipv4', 'tcp', 'rx', 2000, 10, 443)
        agg.record('8.8.8.8', 'ipv4', 'tcp', 'tx', 500, 10, 443)
        agg.record('2606:4700::1111', 'ipv6', 'udp', 'rx', 4000, 20, 443)

        snap = agg.snapshot()
        by_key = {(e['ip'], e['proto']): e for e in snap['entries']}
        v4 = by_key[('8.8.8.8', 'tcp')]
        self.assertEqual(v4['rx_total'], 2000)
        self.assertEqual(v4['tx_total'], 500)
        self.assertAlmostEqual(v4['rx_bps'], 1000.0)
        self.assertAlmostEqual(v4['tx_bps'], 250.0)
        self.assertEqual(v4['procs'], ['chrome.exe'])
        self.assertEqual(v4['ports'], [443])

        # Advance past rate window: rates drop to 0, totals remain cumulative
        now[0] += 3.0
        snap2 = agg.snapshot()
        by_key2 = {(e['ip'], e['proto']): e for e in snap2['entries']}
        self.assertEqual(by_key2[('8.8.8.8', 'tcp')]['rx_total'], 2000)
        self.assertEqual(by_key2[('8.8.8.8', 'tcp')]['rx_bps'], 0.0)


class DiskEtwServerNetEndpointTests(unittest.TestCase):
    def test_serves_net_ip_independently_of_disk_io(self):
        class _FakeDisk:
            def __init__(self):
                self.started = 0
                self.stopped = 0
            def start(self):
                self.started += 1
                return True
            def stop(self):
                self.stopped += 1
            def snapshot(self):
                return {'by_disk': {}, 'top': []}

        class _FakeNet:
            def __init__(self):
                self.started = 0
                self.stopped = 0
            def start(self):
                self.started += 1
                return True
            def stop(self):
                self.stopped += 1
            def snapshot(self):
                return {
                    'boot_id': 'abc123',
                    'entries': [{'ip': '1.1.1.1', 'family': 'ipv4', 'proto': 'tcp',
                                 'rx_total': 1234, 'tx_total': 567, 'rx_bps': 100.0, 'tx_bps': 50.0,
                                 'procs': ['chrome.exe'], 'ports': [443], 'last_ts': 1000.0}],
                }

        disk = _FakeDisk()
        net = _FakeNet()
        srv = DiskEtwServer(collector=disk, net_collector=net, port=0)
        srv.start()
        try:
            from net_etw import fetch_net_etw
            data = fetch_net_etw(f'http://127.0.0.1:{srv.port}/net-ip', timeout=2)
            self.assertIsNotNone(data)
            self.assertTrue(data['ok'])
            self.assertEqual(data['boot_id'], 'abc123')
            self.assertEqual(len(data['entries']), 1)
            self.assertEqual(net.started, 1)
            self.assertEqual(disk.started, 0)  # Disk ETW stayed stopped!
        finally:
            srv.stop()
        self.assertEqual(net.stopped, 1)


if __name__ == '__main__':
    unittest.main()
