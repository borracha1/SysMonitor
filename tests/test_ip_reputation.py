"""Unit tests for ip_reputation.py (parsers, CIDR bisect index, heuristics, cache, scoring)."""
from pathlib import Path
import tempfile
import unittest

from ip_reputation import (
    CidrIndex,
    IpReputationChecker,
    build_lookup_urls,
    classify_risk_level,
    parse_plain_ip_list,
    parse_spamhaus_asn_ndjson,
    parse_spamhaus_cidr_ndjson,
)


class PureReputationParsersTests(unittest.TestCase):
    def test_parse_plain_ip_list_handles_comments_v4_v6_and_skips_cidrs(self):
        raw = """
        # Feodo comment
        198.51.100.10
        198.51.100.10   # duplicate
        ; semicolon comment
        2001:db8::0001
        192.0.2.0/24
        not-an-ip
        """
        ips = parse_plain_ip_list(raw)
        self.assertEqual(ips, ['198.51.100.10', '2001:db8::1'])

    def test_parse_spamhaus_cidr_and_asn_ndjson(self):
        cidr_ndjson = '\n'.join([
            '{"cidr":"198.51.100.0/24","sbl":"SBL1"}',
            '{"cidr":"2001:db8:bad::/48","sbl":"SBL2"}',
            '{"type":"metadata","timestamp":1710000000,"count":2}',
            'invalid json line',
        ])
        self.assertEqual(
            parse_spamhaus_cidr_ndjson(cidr_ndjson),
            ['198.51.100.0/24', '2001:db8:bad::/48'],
        )

        asn_ndjson = '\n'.join([
            '{"asn":64512,"asname":"BAD-BULLETPROOF","cc":"XX"}',
            '{"asn":"AS64513","domain":"evil.example"}',
            '{"type":"metadata","count":2}',
        ])
        asns = parse_spamhaus_asn_ndjson(asn_ndjson)
        self.assertEqual(asns, {'AS64512': 'BAD-BULLETPROOF', 'AS64513': 'evil.example'})

    def test_cidr_index_handles_overlapping_v4_and_v6_ranges(self):
        import ipaddress
        idx = CidrIndex([
            ('198.51.100.0/24', 'spamhaus_drop_v4'),
            ('198.51.100.128/25', 'extra_feed'),
            ('2001:db8:dead::/48', 'spamhaus_drop_v6'),
        ])
        self.assertEqual(idx.count(), 3)
        hits_lo = idx.lookup(ipaddress.ip_address('198.51.100.5'))
        self.assertEqual(hits_lo, [('198.51.100.0/24', 'spamhaus_drop_v4')])
        hits_hi = idx.lookup(ipaddress.ip_address('198.51.100.200'))
        self.assertEqual(len(hits_hi), 2)
        hits_v6 = idx.lookup(ipaddress.ip_address('2001:db8:dead::42'))
        self.assertEqual(hits_v6, [('2001:db8:dead::/48', 'spamhaus_drop_v6')])
        self.assertEqual(idx.lookup(ipaddress.ip_address('8.8.8.8')), [])

    def test_build_lookup_urls_and_risk_levels(self):
        urls = build_lookup_urls('8.8.8.8')
        self.assertIn('abuseipdb.com/check/8.8.8.8', urls['abuseipdb'])
        self.assertIn('virustotal.com/gui/ip-address/8.8.8.8', urls['virustotal'])
        self.assertIn('shodan.io/host/8.8.8.8', urls['shodan'])
        self.assertEqual(build_lookup_urls('not-valid'), {})

        self.assertEqual(classify_risk_level(90, True, True)[0], 'critical')
        self.assertEqual(classify_risk_level(70, True, True)[0], 'high')
        self.assertEqual(classify_risk_level(45, True, True)[0], 'medium')
        self.assertEqual(classify_risk_level(30, True, True)[0], 'low')
        self.assertEqual(classify_risk_level(0, True, True)[0], 'clean')
        self.assertEqual(classify_risk_level(0, False, True)[0], 'none')
        self.assertEqual(classify_risk_level(90, True, False)[0], 'none')


class IpReputationCheckerTests(unittest.TestCase):
    def test_refresh_cache_and_assess_feeds_plus_heuristics(self):
        fake_http = {
            'feodo': '198.51.100.50\n',
            'drop_v4': '{"cidr":"203.0.113.0/24","sbl":"SBL9"}\n{"type":"metadata","count":1}\n',
            'drop_v6': '{"cidr":"2001:db8:beef::/48","sbl":"SBL10"}\n',
            'asndrop': '{"asn":64500,"asname":"EVIL-HOST"}\n',
            'et': '192.0.2.77\n',
            'cins': '192.0.2.88\n',
            'tor': '192.0.2.99\n',
        }

        def _fetcher(url, timeout=8.0):
            if 'feodotracker' in url:
                return fake_http['feodo']
            if 'drop_v4' in url:
                return fake_http['drop_v4']
            if 'drop_v6' in url:
                return fake_http['drop_v6']
            if 'asndrop' in url:
                return fake_http['asndrop']
            if 'emergingthreats' in url:
                return fake_http['et']
            if 'cinsscore' in url:
                return fake_http['cins']
            if 'torproject' in url:
                return fake_http['tor']
            raise RuntimeError(f'unexpected url {url}')

        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / 'ip-reputation-cache.json'
            checker = IpReputationChecker(cache_path=cache, http_get_text=_fetcher, wall_clock=lambda: 1000.0)
            st = checker.refresh_sync()
            self.assertEqual(st['feeds_ok'], st['feeds_total'])
            self.assertGreaterEqual(st['total_entries'], 7)
            self.assertTrue(cache.is_file())

            # Reload from disk cache without hitting network
            checker2 = IpReputationChecker(
                cache_path=cache,
                http_get_text=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError('should not fetch')),
                wall_clock=lambda: 1500.0,
            )
            self.assertFalse(checker2.is_stale())

            # 1. Feodo C2 -> critical
            r_c2 = checker2.assess_row({'ip': '198.51.100.50', 'scope': 'public', 'ports': ['443'], 'info': {}})
            self.assertEqual(r_c2['level'], 'critical')
            self.assertTrue(r_c2['is_suspicious'])
            self.assertIn('Feodo Tracker (Botnet C2)', r_c2['sources'])

            # 2. Spamhaus DROP v4 CIDR -> high
            r_drop4 = checker2.assess_row({'ip': '203.0.113.42', 'scope': 'public', 'ports': ['443'], 'info': {}})
            self.assertEqual(r_drop4['level'], 'high')
            self.assertIn('203.0.113.0/24', ' '.join(r_drop4['reasons']))

            # 3. Spamhaus DROP v6 CIDR -> high
            r_drop6 = checker2.assess_row({'ip': '2001:db8:beef::1', 'scope': 'public', 'ports': ['443'], 'info': {}})
            self.assertEqual(r_drop6['level'], 'high')

            # 4. Spamhaus ASN-DROP -> high even on unlisted IP
            r_asn = checker2.assess_row({'ip': '93.184.216.34', 'scope': 'public', 'ports': ['443'], 'info': {'asn': 'AS64500'}})
            self.assertEqual(r_asn['level'], 'high')
            self.assertIn('AS64500', ' '.join(r_asn['reasons']))

            # 5. Tor Exit Node -> low (Atenção)
            r_tor = checker2.assess_row({'ip': '192.0.2.99', 'scope': 'public', 'ports': ['443'], 'info': {}})
            self.assertEqual(r_tor['level'], 'low')
            self.assertTrue(r_tor['is_suspicious'])

            # 6. Offline heuristics: high-risk port 4444 + Temp process -> critical/high
            r_heur = checker2.assess_row({
                'ip': '93.184.216.34', 'scope': 'public', 'ports': ['4444'],
                'proc_paths': {'weird.exe': r'C:\Users\mateu\AppData\Local\Temp\weird.exe'},
                'info': {'org': 'Unknown'},
            })
            self.assertTrue(r_heur['is_suspicious'])
            self.assertGreaterEqual(r_heur['score'], 80)
            self.assertIn('4444', ' '.join(r_heur['reasons']))
            self.assertIn('weird.exe', ' '.join(r_heur['reasons']))

            # 7. Anomalous unattributed upload (>10MB, >=5x download, no org/isp/ptr)
            r_up = checker2.assess_row({
                'ip': '93.184.216.35', 'scope': 'public', 'ports': ['443'],
                'rx_bytes': 1024, 'tx_bytes': 15 * 1024 * 1024,
                'info': {'status': 'complete'},
            })
            self.assertTrue(r_up['is_suspicious'])
            self.assertEqual(r_up['level'], 'low')

            # 8. Private/LAN IP is NEVER flagged even on port 445/3389
            r_lan = checker2.assess_row({'ip': '192.168.1.10', 'scope': 'private', 'ports': ['445', '3389'], 'info': {}})
            self.assertFalse(r_lan['is_suspicious'])
            self.assertEqual(r_lan['level'], 'none')

            # 9. Clean public IP -> clean ('✓ OK')
            r_ok = checker2.assess_row({'ip': '8.8.8.8', 'scope': 'public', 'ports': ['443'], 'info': {'org': 'Google LLC'}})
            self.assertFalse(r_ok['is_suspicious'])
            self.assertEqual(r_ok['level'], 'clean')
            self.assertEqual(r_ok['label'], '✓ OK')

    def test_feed_fallback_url_is_used_when_primary_fails(self):
        calls = []

        def _fetcher(url, timeout=8.0):
            calls.append(url)
            if 'primary' in url:
                raise TimeoutError('timed out')
            return '198.51.100.77\n'

        custom_feeds = ({
            'id': 'tor_exit',
            'name': 'Tor Exit Nodes',
            'url': 'https://primary.invalid/tor',
            'fallback_urls': ('https://mirror.invalid/tor',),
            'format': 'plain_ips',
            'score': 30,
            'reason': 'Tor',
        },)
        checker = IpReputationChecker(cache_path=None, http_get_text=_fetcher, feeds=custom_feeds, wall_clock=lambda: 1000.0)
        st = checker.refresh_sync()
        self.assertEqual(st['feeds_ok'], 1)
        self.assertEqual(st['total_ips'], 1)
        self.assertEqual(len(calls), 2)
        res = checker.assess_row({'ip': '198.51.100.77', 'scope': 'public', 'info': {}})
        self.assertTrue(res['is_suspicious'])


if __name__ == '__main__':
    unittest.main()
