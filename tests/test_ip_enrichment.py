"""Unit tests for ip_enrichment.py (parsers, local IP privacy, cache TTL, fallback, RDAP)."""
from pathlib import Path
import tempfile
import unittest

from ip_enrichment import (
    IpEnricher,
    parse_ipinfo_payload,
    parse_ipwhois_payload,
    parse_rdap_payload,
)
from ip_history import IpHistoryStore


class PayloadParserTests(unittest.TestCase):
    def test_parse_ipwhois(self):
        parsed = parse_ipwhois_payload({
            'success': True,
            'country': 'Brazil',
            'country_code': 'BR',
            'continent': 'South America',
            'region': 'São Paulo',
            'city': 'São Paulo',
            'postal': '01000-000',
            'latitude': -23.5505,
            'longitude': -46.6333,
            'timezone': {'id': 'America/Sao_Paulo'},
            'connection': {
                'asn': 15169,
                'org': 'Google LLC',
                'isp': 'Google LLC',
                'domain': 'google.com',
                'type': 'Corporate',
            },
        })
        self.assertEqual(parsed['asn'], 'AS15169')
        self.assertEqual(parsed['country_code'], 'BR')
        self.assertEqual(parsed['city'], 'São Paulo')
        self.assertEqual(parsed['timezone'], 'America/Sao_Paulo')
        self.assertEqual(parsed['domain'], 'google.com')
        self.assertIsNone(parse_ipwhois_payload({'success': False, 'message': 'reserved'}))

    def test_parse_ipinfo(self):
        parsed = parse_ipinfo_payload({
            'hostname': 'dns.google',
            'city': 'Mountain View',
            'region': 'California',
            'country': 'US',
            'loc': '37.4056,-122.0775',
            'org': 'AS15169 Google LLC',
            'postal': '94043',
            'timezone': 'America/Los_Angeles',
        })
        self.assertEqual(parsed['asn'], 'AS15169')
        self.assertEqual(parsed['org'], 'Google LLC')
        self.assertAlmostEqual(parsed['latitude'], 37.4056)
        self.assertAlmostEqual(parsed['longitude'], -122.0775)
        self.assertEqual(parsed['ptr'], 'dns.google')

    def test_parse_rdap_v4_and_v6(self):
        rdap = parse_rdap_payload({
            'handle': 'NET-142-250-0-0-1',
            'name': 'GOOGLE',
            'country': 'US',
            'port43': 'whois.arin.net',
            'cidr0_cidrs': [{'v4prefix': '142.250.0.0', 'length': 15}],
            'events': [
                {'eventAction': 'registration', 'eventDate': '2012-05-24T17:19:46-04:00'},
                {'eventAction': 'last changed', 'eventDate': '2021-01-11T12:00:00-05:00'},
            ],
            'entities': [
                {
                    'roles': ['registrant'],
                    'vcardArray': ['vcard', [['fn', {}, 'text', 'Google LLC']]],
                    'entities': [
                        {
                            'roles': ['abuse'],
                            'vcardArray': ['vcard', [
                                ['fn', {}, 'text', 'Abuse'],
                                ['email', {}, 'text', 'network-abuse@google.com'],
                            ]],
                        }
                    ],
                }
            ],
            'remarks': [{'title': 'Notice', 'description': ['Assigned to Google']}],
        })
        self.assertEqual(rdap['cidr'], '142.250.0.0/15')
        self.assertEqual(rdap['net_name'], 'GOOGLE')
        self.assertEqual(rdap['rir'], 'ARIN')
        self.assertEqual(rdap['rdap_org'], 'Google LLC')
        self.assertEqual(rdap['abuse_email'], 'network-abuse@google.com')
        self.assertEqual(rdap['rdap_registered'], '2012-05-24')
        self.assertEqual(rdap['rdap_changed'], '2021-01-11')
        self.assertIn('Assigned to Google', rdap['rdap_remarks'])


class IpEnricherBehaviorTests(unittest.TestCase):
    def test_local_ip_never_calls_external_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = IpHistoryStore(Path(tmp) / 'ip.db')
            http_calls = []

            def fake_http(url):
                http_calls.append(url)
                return {}

            enricher = IpEnricher(
                store,
                http_get_json=fake_http,
                rdns_lookup=lambda ip: 'router.lan' if ip == '192.168.1.1' else '',
                rate_limit_s=0.0,
            )
            res = enricher.enrich_one('192.168.1.1')
            self.assertEqual(http_calls, [])
            self.assertEqual(res['scope'], 'private')
            self.assertEqual(res['ptr'], 'router.lan')
            self.assertEqual(res['status'], 'local')
            store.close()

    def test_public_ip_enriches_and_falls_back_to_ipinfo_plus_rdap(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = IpHistoryStore(Path(tmp) / 'ip.db')
            calls = []

            def fake_http(url):
                calls.append(url)
                if 'ipwho.is' in url:
                    raise OSError('timeout')
                if 'ipinfo.io' in url:
                    return {
                        'city': 'Curitiba', 'region': 'Paraná', 'country': 'BR',
                        'loc': '-25.4284,-49.2733', 'org': 'AS28573 Claro S.A.',
                        'timezone': 'America/Sao_Paulo',
                    }
                if 'rdap.org' in url:
                    return {
                        'name': 'CLARO-NET',
                        'country': 'BR',
                        'links': [{'href': 'https://rdap.registro.br/ip/200.1.2.3'}],
                        'cidr0_cidrs': [{'v4prefix': '200.1.2.0', 'length': 24}],
                        'events': [{'eventAction': 'registration', 'eventDate': '2015-01-01T00:00:00Z'}],
                        'entities': [{'roles': ['abuse'], 'vcardArray': ['vcard', [['email', {}, 'text', 'abuse@claro.com.br']]]}],
                    }
                return {}

            enricher = IpEnricher(
                store,
                http_get_json=fake_http,
                rdns_lookup=lambda ip: 'host.claro.net.br',
                rate_limit_s=0.0,
            )
            res = enricher.enrich_one('200.1.2.3')
            self.assertEqual(res['status'], 'complete')
            self.assertEqual(res['asn'], 'AS28573')
            self.assertEqual(res['org'], 'Claro S.A.')
            self.assertEqual(res['city'], 'Curitiba')
            self.assertEqual(res['cidr'], '200.1.2.0/24')
            self.assertEqual(res['rir'], 'LACNIC / NIC.br')
            self.assertEqual(res['abuse_email'], 'abuse@claro.com.br')
            self.assertEqual(res['ptr'], 'host.claro.net.br')

            # Cached entry should not be re-enqueued unless force=True
            self.assertFalse(enricher.enqueue('200.1.2.3'))
            self.assertTrue(enricher.enqueue('200.1.2.3', force=True))
            store.close()


if __name__ == '__main__':
    unittest.main()
