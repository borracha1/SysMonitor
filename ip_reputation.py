"""IP reputation and suspicious connection analysis for SysMonitor (IPv4 & IPv6).

Privacy-first architecture using Python stdlib only:
1. Downloads public threat-intelligence blocklists locally (Spamhaus DROP v4/v6/ASN-DROP,
   abuse.ch Feodo Tracker C2, Emerging Threats Compromised IPs, CINS Army, Tor Exit Nodes)
   and caches them atomically in JSON. User IPs are NEVER sent to any third-party reputation API.
2. Indexes exact IPs (O(1)), ASNs (O(1)), and IPv4/IPv6 CIDR blocks (O(log N) via bisect)
   for instant, zero-jank UI scoring.
3. Combines feed matches with offline behavioral heuristics (high-risk public remote ports,
   processes running from temp/public/downloads directories, anomalous unattributed uploads)
   to surface potentially dangerous connections for user inspection and optional Firewall blocking.
"""
import bisect
import ipaddress
import json
import os
from pathlib import Path
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from net_etw import normalize_ip

DEFAULT_CACHE_TTL_S = 6 * 3600.0
HTTP_TIMEOUT_S = 8.0
MAX_FEED_BYTES = 4 * 1024 * 1024  # 4 MB safety cap per feed
USER_AGENT = 'SysMonitor/1.6 (Windows IP Reputation Lists)'

# Public, free, no-API-key threat intelligence feeds.
REPUTATION_FEEDS = (
    {
        'id': 'feodo_c2',
        'name': 'Feodo Tracker (Botnet C2)',
        'url': 'https://feodotracker.abuse.ch/downloads/ipblocklist.txt',
        'format': 'plain_ips',
        'score': 90,
        'reason': 'Servidor C2 ativo de botnet/malware (abuse.ch Feodo)',
    },
    {
        'id': 'spamhaus_drop_v4',
        'name': 'Spamhaus DROP (IPv4)',
        'url': 'https://www.spamhaus.org/drop/drop_v4.json',
        'format': 'spamhaus_cidr',
        'score': 75,
        'reason': 'Bloco IPv4 malicioso/sequestrado (Spamhaus DROP)',
    },
    {
        'id': 'spamhaus_drop_v6',
        'name': 'Spamhaus DROPv6 (IPv6)',
        'url': 'https://www.spamhaus.org/drop/drop_v6.json',
        'format': 'spamhaus_cidr',
        'score': 75,
        'reason': 'Bloco IPv6 malicioso/sequestrado (Spamhaus DROPv6)',
    },
    {
        'id': 'spamhaus_asndrop',
        'name': 'Spamhaus ASN-DROP',
        'url': 'https://www.spamhaus.org/drop/asndrop.json',
        'format': 'spamhaus_asn',
        'score': 70,
        'reason': 'ASN malicioso / bulletproof hosting (Spamhaus ASN-DROP)',
    },
    {
        'id': 'et_compromised',
        'name': 'Emerging Threats (Comprometidos)',
        'url': 'https://rules.emergingthreats.net/blockrules/compromised-ips.txt',
        'format': 'plain_ips',
        'score': 65,
        'reason': 'IP comprometido / origem de ataques (Emerging Threats)',
    },
    {
        'id': 'cins_army',
        'name': 'CINS Army (Baixa Reputação)',
        'url': 'https://cinsscore.com/list/ci-badguys.txt',
        'format': 'plain_ips',
        'score': 50,
        'reason': 'IP com baixa reputação / varreduras maliciosas (CINS Army)',
    },
    {
        'id': 'tor_exit',
        'name': 'Tor Exit Nodes',
        'url': 'https://check.torproject.org/torbulkexitlist',
        'fallback_urls': (
            'https://raw.githubusercontent.com/SecOps-Institute/Tor-IP-Addresses/master/tor-exit-nodes.lst',
        ),
        'format': 'plain_ips',
        'score': 30,
        'reason': 'Nó de saída da rede anônima Tor',
    },
)

FEEDS_BY_ID = {f['id']: f for f in REPUTATION_FEEDS}

# Offline behavioral heuristics (applied only to public Internet IPs)
HIGH_RISK_PORTS = {
    23: 'Telnet sem criptografia (porta 23)',
    445: 'SMB exposto na internet pública (porta 445)',
    1337: 'Porta incomum associada a backdoor/RAT (1337)',
    2323: 'Telnet alternativo (porta 2323)',
    3333: 'Pool de mineração Stratum (porta 3333)',
    3389: 'RDP exposto na internet pública (porta 3389)',
    4444: 'Porta comum de reverse shell/Metasploit (4444)',
    4445: 'Porta comum de reverse shell (4445)',
    5900: 'VNC exposto na internet pública (porta 5900)',
    6666: 'Porta IRC frequentemente usada por botnets (6666)',
    6667: 'Porta IRC frequentemente usada por botnets (6667)',
    6697: 'Porta IRC/TLS frequentemente usada por botnets (6697)',
    14444: 'Pool de mineração Stratum (porta 14444)',
    31337: 'Porta clássica de backdoor/trojan (31337)',
    45700: 'Pool de mineração Stratum (porta 45700)',
}

MEDIUM_RISK_PORTS = {
    1080: 'Proxy SOCKS público (porta 1080)',
    5555: 'Porta ADB remoto / serviço incomum (5555)',
    9001: 'Porta típica da rede Tor (9001)',
    9030: 'Porta de diretório Tor (9030)',
    9050: 'Porta proxy Tor (9050)',
    9051: 'Porta controle Tor (9051)',
}

SUSPICIOUS_PATH_MARKERS = (
    ('\\temp\\', 'pasta temporária (Temp)'),
    ('\\tmp\\', 'pasta temporária (Tmp)'),
    ('\\users\\public\\', 'pasta pública (Users\\Public)'),
    ('\\downloads\\', 'pasta Downloads'),
    ('\\$recycle.bin\\', 'Lixeira ($Recycle.Bin)'),
)

RISK_LEVEL_RANK = {
    'critical': 4,
    'high': 3,
    'medium': 2,
    'low': 1,
    'clean': 0,
    'none': 0,
}

ANOMALOUS_UPLOAD_MIN_BYTES = 10 * 1024 * 1024  # 10 MB


# -- Pure parsers -------------------------------------------------------------
def parse_plain_ip_list(text):
    """Parse newline-delimited IPv4/IPv6 text lists, skipping comments and invalid lines."""
    ips = set()
    if not text or not isinstance(text, str):
        return []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#') or line.startswith(';'):
            continue
        # Strip inline comments or trailing metadata columns.
        token = line.split('#', 1)[0].split(';', 1)[0].strip()
        if not token:
            continue
        token = token.split()[0].split(',')[0].strip()
        if '/' in token:
            continue
        norm, _fam = normalize_ip(token)
        if norm:
            ips.add(norm)
    return sorted(ips)


def parse_spamhaus_cidr_ndjson(text):
    """Parse Spamhaus DROP/DROPv6 NDJSON (or legacy ';' text) into canonical CIDR strings."""
    cidrs = set()
    if not text or not isinstance(text, str):
        return []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(';'):
            continue
        cidr_raw = ''
        if line.startswith('{'):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get('type') == 'metadata':
                continue
            cidr_raw = str(obj.get('cidr') or '').strip()
        else:
            cidr_raw = line.split(';', 1)[0].strip().split()[0]
        if not cidr_raw or '/' not in cidr_raw:
            continue
        try:
            net = ipaddress.ip_network(cidr_raw, strict=False)
            cidrs.add(str(net))
        except ValueError:
            continue
    return sorted(cidrs)


def parse_spamhaus_asn_ndjson(text):
    """Parse Spamhaus ASN-DROP NDJSON into {'AS12345': 'ASNAME'} dict."""
    asns = {}
    if not text or not isinstance(text, str):
        return asns
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith('{'):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get('type') == 'metadata':
            continue
        asn_val = obj.get('asn')
        if asn_val is None or asn_val == '':
            continue
        s = str(asn_val).strip().upper()
        if s.isdigit():
            s = f'AS{s}'
        elif not s.startswith('AS'):
            continue
        asname = str(obj.get('asname') or obj.get('domain') or '').strip()
        asns[s] = asname
    return asns


def parse_feed_payload(feed_format, text):
    if feed_format == 'plain_ips':
        return {'ips': parse_plain_ip_list(text)}
    if feed_format == 'spamhaus_cidr':
        return {'cidrs': parse_spamhaus_cidr_ndjson(text)}
    if feed_format == 'spamhaus_asn':
        return {'asns': parse_spamhaus_asn_ndjson(text)}
    return {}


# -- Fast O(log N) CIDR index -------------------------------------------------
class CidrIndex:
    """Sorted interval index for IPv4/IPv6 CIDR matching in O(log N) even with overlaps."""

    def __init__(self, entries=()):
        # entries: iterable of (cidr_str, feed_id)
        v4 = []
        v6 = []
        for cidr_str, feed_id in entries:
            try:
                net = ipaddress.ip_network(cidr_str, strict=False)
            except ValueError:
                continue
            item = (int(net.network_address), int(net.broadcast_address), str(net), feed_id)
            if net.version == 4:
                v4.append(item)
            else:
                v6.append(item)
        self._v4 = self._prepare(v4)
        self._v6 = self._prepare(v6)

    @staticmethod
    def _prepare(items):
        if not items:
            return ([], [], [])
        items.sort(key=lambda x: (x[0], -x[1]))
        starts = [x[0] for x in items]
        prefix_max_end = []
        cur_max = -1
        for x in items:
            if x[1] > cur_max:
                cur_max = x[1]
            prefix_max_end.append(cur_max)
        return (starts, items, prefix_max_end)

    def count(self):
        return len(self._v4[1]) + len(self._v6[1])

    def lookup(self, addr_obj):
        """Return list of (cidr_str, feed_id) matching an ipaddress.IPv4Address/IPv6Address."""
        starts, items, prefix_max = self._v4 if addr_obj.version == 4 else self._v6
        if not items:
            return []
        ip_int = int(addr_obj)
        idx = bisect.bisect_right(starts, ip_int) - 1
        hits = []
        while idx >= 0 and prefix_max[idx] >= ip_int:
            s, e, cidr_str, feed_id = items[idx]
            if s <= ip_int <= e:
                hits.append((cidr_str, feed_id))
            idx -= 1
        return hits


# -- Score/level helpers & on-demand lookup URLs ------------------------------
def classify_risk_level(score, lists_loaded=True, is_public=True):
    """Map numeric risk score (0..100) to (level_code, display_label)."""
    sc = max(0, min(100, int(round(score))))
    if not is_public:
        return 'none', '--'
    if sc >= 85:
        return 'critical', '🔴 Crítico'
    if sc >= 60:
        return 'high', '🔴 Alto risco'
    if sc >= 40:
        return 'medium', '🟠 Suspeito'
    if sc >= 25:
        return 'low', '🟡 Atenção'
    return ('clean', '✓ OK') if lists_loaded else ('none', '--')


def build_lookup_urls(ip):
    """Build safe on-demand external investigation URLs for a public IP (never auto-fetched)."""
    norm, _fam = normalize_ip(ip)
    if not norm:
        return {}
    quoted = urllib.parse.quote(norm, safe=':')
    return {
        'abuseipdb': f'https://www.abuseipdb.com/check/{quoted}',
        'virustotal': f'https://www.virustotal.com/gui/ip-address/{quoted}',
        'shodan': f'https://www.shodan.io/host/{quoted}',
    }


def _evaluate_heuristics(row):
    """Pure offline behavioral heuristics for a public IP row. Returns (score, reasons_list)."""
    if row.get('scope') != 'public':
        return 0, []

    score = 0
    reasons = []

    # 1. Remote ports check
    high_hits = []
    med_hits = []
    for raw_p in (row.get('ports') or ()):
        try:
            port = int(raw_p)
        except (TypeError, ValueError):
            continue
        if port in HIGH_RISK_PORTS:
            high_hits.append(HIGH_RISK_PORTS[port])
        elif port in MEDIUM_RISK_PORTS:
            med_hits.append(MEDIUM_RISK_PORTS[port])
    if high_hits:
        score += 45
        reasons.append('Porta de alto risco: ' + '; '.join(high_hits[:3]))
    elif med_hits:
        score += 25
        reasons.append('Porta incomum: ' + '; '.join(med_hits[:3]))

    # 2. Process running from temporary / public / downloads folder
    proc_paths = row.get('proc_paths') or {}
    susp_procs = []
    for pname, pexe in proc_paths.items():
        low_path = str(pexe or '').replace('/', '\\').lower()
        if not low_path:
            continue
        for marker, label in SUSPICIOUS_PATH_MARKERS:
            if marker in low_path:
                susp_procs.append(f'{pname} em {label}')
                break
    if susp_procs:
        score += 35
        reasons.append('Executável em pasta incomum: ' + ', '.join(sorted(set(susp_procs))[:3]))

    # 3. Large asymmetric upload to completely unattributed destination
    tx = int(row.get('tx_bytes') or 0)
    rx = int(row.get('rx_bytes') or 0)
    info = row.get('info') or {}
    info_status = info.get('status') or ''
    has_identity = bool(info.get('org') or info.get('isp') or info.get('ptr') or info.get('net_name'))
    if (
        tx >= ANOMALOUS_UPLOAD_MIN_BYTES
        and tx >= 5 * max(rx, 1)
        and not has_identity
        and info_status not in ('', 'pending')
    ):
        score += 25
        mb = tx / (1024 * 1024)
        reasons.append(f'Upload elevado ({mb:.1f} MB) sem organização/rDNS identificados')

    return score, reasons


# -- Default HTTP text fetcher ------------------------------------------------
def default_http_get_text(url, timeout=HTTP_TIMEOUT_S):
    req = urllib.request.Request(
        url,
        headers={
            'User-Agent': USER_AGENT,
            'Accept': 'text/plain, application/json, application/x-ndjson, */*',
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(MAX_FEED_BYTES)
    return raw.decode('utf-8', errors='replace')


# -- Checker with local JSON cache & background refresh -----------------------
class IpReputationChecker:
    """Maintains cached public threat-intelligence lists and assesses IP rows locally."""

    def __init__(self, cache_path=None, http_get_text=default_http_get_text,
                 ttl_s=DEFAULT_CACHE_TTL_S, feeds=REPUTATION_FEEDS,
                 on_updated=None, log=None, wall_clock=time.time):
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.http_get_text = http_get_text
        self.ttl_s = max(60.0, float(ttl_s))
        self.feeds = tuple(feeds)
        self.on_updated = on_updated
        self.log = log
        self.wall_clock = wall_clock

        self._lock = threading.RLock()
        self._refreshing = False
        self._last_refresh_ts = 0.0
        self._feed_data = {}   # feed_id -> {'ips': [...]} / {'cidrs': [...]} / {'asns': {...}}
        self._feed_meta = {}   # feed_id -> {'updated_ts', 'count', 'ok', 'error', 'name'}
        self._ip_index = {}    # canonical_ip -> tuple[feed_id, ...]
        self._asn_index = {}   # 'AS12345' -> (asname, feed_id)
        self._cidr_index = CidrIndex()

        self._load_cache()

    def _rebuild_indexes_locked(self):
        ip_map = {}
        asn_map = {}
        cidr_entries = []
        for feed in self.feeds:
            fid = feed['id']
            pdata = self._feed_data.get(fid) or {}
            for ip in pdata.get('ips', ()):
                ip_map.setdefault(ip, []).append(fid)
            for cidr in pdata.get('cidrs', ()):
                cidr_entries.append((cidr, fid))
            for asn, asname in (pdata.get('asns') or {}).items():
                asn_map[asn] = (asname, fid)
        self._ip_index = {k: tuple(v) for k, v in ip_map.items()}
        self._asn_index = asn_map
        self._cidr_index = CidrIndex(cidr_entries)

    def _load_cache(self):
        if self.cache_path is None or not self.cache_path.is_file():
            return
        try:
            raw = json.loads(self.cache_path.read_text(encoding='utf-8'))
            if not isinstance(raw, dict):
                return
            with self._lock:
                self._last_refresh_ts = float(raw.get('last_refresh_ts') or 0.0)
                if isinstance(raw.get('feed_data'), dict):
                    self._feed_data = dict(raw['feed_data'])
                if isinstance(raw.get('feed_meta'), dict):
                    self._feed_meta = dict(raw['feed_meta'])
                self._rebuild_indexes_locked()
        except Exception as exc:
            if self.log:
                self.log(f'ip reputation cache load error: {exc}')

    def _save_cache(self):
        if self.cache_path is None:
            return
        with self._lock:
            payload = {
                'version': 1,
                'last_refresh_ts': self._last_refresh_ts,
                'feed_meta': self._feed_meta,
                'feed_data': self._feed_data,
            }
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = Path(f'{self.cache_path}.tmp.{os.getpid()}')
            tmp_path.write_text(json.dumps(payload, separators=(',', ':')), encoding='utf-8')
            os.replace(tmp_path, self.cache_path)
        except Exception as exc:
            if self.log:
                self.log(f'ip reputation cache save error: {exc}')

    @property
    def refreshing(self):
        with self._lock:
            return self._refreshing

    def is_stale(self, now=None):
        wall = self.wall_clock() if now is None else float(now)
        with self._lock:
            if self._last_refresh_ts <= 0:
                return True
            return (wall - self._last_refresh_ts) >= self.ttl_s

    def stats(self):
        """Return summary statistics of loaded threat-intelligence feeds for UI display."""
        with self._lock:
            feeds_out = []
            for feed in self.feeds:
                fid = feed['id']
                meta = self._feed_meta.get(fid) or {}
                feeds_out.append({
                    'id': fid,
                    'name': feed['name'],
                    'ok': bool(meta.get('ok', False)),
                    'count': int(meta.get('count', 0)),
                    'updated_ts': float(meta.get('updated_ts', 0.0)),
                    'error': str(meta.get('error', '')),
                })
            return {
                'refreshing': self._refreshing,
                'last_refresh_ts': self._last_refresh_ts,
                'total_ips': len(self._ip_index),
                'total_cidrs': self._cidr_index.count(),
                'total_asns': len(self._asn_index),
                'total_entries': len(self._ip_index) + self._cidr_index.count() + len(self._asn_index),
                'feeds_ok': sum(1 for f in feeds_out if f['ok']),
                'feeds_total': len(feeds_out),
                'feeds': feeds_out,
            }

    def refresh_sync(self):
        """Synchronously download all configured public feeds and rebuild local indexes."""
        with self._lock:
            if self._refreshing:
                return self.stats()
            self._refreshing = True

        now = self.wall_clock()
        any_ok = False
        try:
            for feed in self.feeds:
                fid = feed['id']
                urls = (feed['url'],) + tuple(feed.get('fallback_urls') or ())
                last_exc = None
                text = None
                for u in urls:
                    try:
                        text = self.http_get_text(u, timeout=HTTP_TIMEOUT_S)
                        last_exc = None
                        break
                    except Exception as exc:
                        last_exc = exc
                if last_exc is None and text is not None:
                    parsed = parse_feed_payload(feed['format'], text)
                    count = (
                        len(parsed.get('ips', ()))
                        + len(parsed.get('cidrs', ()))
                        + len(parsed.get('asns', ()))
                    )
                    with self._lock:
                        self._feed_data[fid] = parsed
                        self._feed_meta[fid] = {
                            'name': feed['name'],
                            'updated_ts': now,
                            'count': count,
                            'ok': True,
                            'error': '',
                        }
                    any_ok = True
                else:
                    err_txt = str(last_exc or 'erro desconhecido')[:140]
                    with self._lock:
                        prev = self._feed_meta.get(fid) or {}
                        self._feed_meta[fid] = {
                            'name': feed['name'],
                            'updated_ts': float(prev.get('updated_ts') or 0.0),
                            'count': int(prev.get('count') or 0),
                            'ok': False,
                            'error': err_txt,
                        }
                    if self.log:
                        self.log(f'ip reputation feed {fid} error: {err_txt}')

            with self._lock:
                if any_ok:
                    self._last_refresh_ts = now
                self._rebuild_indexes_locked()
            if any_ok:
                self._save_cache()
        finally:
            with self._lock:
                self._refreshing = False

        if self.on_updated is not None:
            try:
                self.on_updated()
            except Exception:
                pass
        return self.stats()

    def refresh_async(self, force=False):
        """Trigger a background feed refresh if stale or forced. Returns True if started."""
        if not force and not self.is_stale():
            return False
        with self._lock:
            if self._refreshing:
                return False
        t = threading.Thread(target=self.refresh_sync, daemon=True, name='IpReputationRefresh')
        t.start()
        return True

    def assess_row(self, row):
        """Evaluate reputation & suspicious indicators for a report row (fast, local-only)."""
        ip = row.get('ip') or ''
        is_public = row.get('scope') == 'public'
        if not ip or not is_public:
            return {
                'level': 'none',
                'score': 0,
                'label': '--',
                'is_suspicious': False,
                'sources': [],
                'reasons': [],
            }

        score = 0
        sources = []
        reasons = []
        matched_feed_ids = set()

        with self._lock:
            lists_loaded = (len(self._ip_index) + self._cidr_index.count() + len(self._asn_index)) > 0

            # 1. Exact IP match (O(1))
            for fid in self._ip_index.get(ip, ()):
                if fid in matched_feed_ids:
                    continue
                matched_feed_ids.add(fid)
                fdef = FEEDS_BY_ID.get(fid)
                if fdef:
                    score += fdef['score']
                    sources.append(fdef['name'])
                    reasons.append(fdef['reason'])

            # 2. CIDR match (O(log N))
            try:
                addr_obj = ipaddress.ip_address(ip)
            except ValueError:
                addr_obj = None
            if addr_obj is not None:
                for cidr_str, fid in self._cidr_index.lookup(addr_obj):
                    if fid in matched_feed_ids:
                        continue
                    matched_feed_ids.add(fid)
                    fdef = FEEDS_BY_ID.get(fid)
                    if fdef:
                        score += fdef['score']
                        sources.append(fdef['name'])
                        reasons.append(f"{fdef['reason']} ({cidr_str})")

            # 3. ASN match (O(1))
            info = row.get('info') or {}
            asn = str(info.get('asn') or '').strip().upper()
            if asn and asn in self._asn_index:
                asname, fid = self._asn_index[asn]
                if fid not in matched_feed_ids:
                    matched_feed_ids.add(fid)
                    fdef = FEEDS_BY_ID.get(fid)
                    if fdef:
                        score += fdef['score']
                        sources.append(fdef['name'])
                        extra = f' · {asname}' if asname else ''
                        reasons.append(f"{fdef['reason']} ({asn}{extra})")

        # 4. Offline behavioral heuristics
        h_score, h_reasons = _evaluate_heuristics(row)
        if h_score > 0:
            score += h_score
            sources.append('Análise local')
            reasons.extend(h_reasons)

        score = min(100, score)
        level, label = classify_risk_level(score, lists_loaded=lists_loaded, is_public=True)
        return {
            'level': level,
            'score': score,
            'label': label,
            'is_suspicious': score >= 25,
            'sources': sources,
            'reasons': reasons,
        }
