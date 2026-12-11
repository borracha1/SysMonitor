"""Detailed IP origin enrichment (IPv4 & IPv6) with SQLite caching and background queue.

Combines four sources using stdlib only:
1. Offline scope classification (LAN, loopback, link-local, CGNAT, multicast, public).
   Non-public IPs NEVER leave the PC to external GeoIP/RDAP APIs.
2. Reverse DNS (PTR) via socket.gethostbyaddr.
3. GeoIP + ASN + ISP + Org + Domain via HTTPS (ipwho.is, fallback ipinfo.io).
4. Authoritative RIR registration via HTTPS RDAP (rdap.org -> LACNIC/ARIN/RIPE/APNIC/AFRINIC):
   CIDR block, NetName, RIR, Abuse email, registration/change dates, and remarks.
"""
import heapq
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from ip_history import classify_ip_scope
from net_etw import normalize_ip

CACHE_TTL_S = 14 * 86400.0
ERROR_RETRY_S = 900.0
HTTP_TIMEOUT_S = 4.0
RATE_LIMIT_S = 0.45
USER_AGENT = 'SysMonitor/1.6 (Windows IP Connections Report)'


# -- Pure payload parsers -----------------------------------------------------
def _safe_float(val):
    if val is None or val == '':
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _format_asn(raw):
    if raw is None or raw == '':
        return ''
    text = str(raw).strip().upper()
    if not text or text == '0':
        return ''
    if text.startswith('AS'):
        return text
    if text.isdigit():
        return f'AS{text}'
    return text


def parse_ipwhois_payload(data):
    """Parse JSON response from https://ipwho.is/{ip}."""
    if not isinstance(data, dict) or data.get('success') is False:
        return None
    conn = data.get('connection') if isinstance(data.get('connection'), dict) else {}
    tz = data.get('timezone') if isinstance(data.get('timezone'), dict) else {}
    tz_id = tz.get('id', '') if isinstance(tz, dict) else str(tz or '')
    return {
        'country': str(data.get('country') or '').strip(),
        'country_code': str(data.get('country_code') or '').strip().upper(),
        'continent': str(data.get('continent') or '').strip(),
        'region': str(data.get('region') or '').strip(),
        'city': str(data.get('city') or '').strip(),
        'postal': str(data.get('postal') or '').strip(),
        'latitude': _safe_float(data.get('latitude')),
        'longitude': _safe_float(data.get('longitude')),
        'timezone': str(tz_id or '').strip(),
        'asn': _format_asn(conn.get('asn')),
        'isp': str(conn.get('isp') or '').strip(),
        'org': str(conn.get('org') or '').strip(),
        'domain': str(conn.get('domain') or '').strip(),
        'conn_type': str(conn.get('type') or '').strip(),
    }


def parse_ipinfo_payload(data):
    """Parse JSON response from https://ipinfo.io/{ip}/json."""
    if not isinstance(data, dict) or data.get('bogon') or data.get('error'):
        return None
    lat = lon = None
    loc = str(data.get('loc') or '')
    if ',' in loc:
        parts = loc.split(',', 1)
        lat = _safe_float(parts[0])
        lon = _safe_float(parts[1])
    raw_org = str(data.get('org') or '').strip()
    asn = ''
    org = raw_org
    if raw_org.upper().startswith('AS'):
        tokens = raw_org.split(None, 1)
        asn = _format_asn(tokens[0])
        org = tokens[1].strip() if len(tokens) > 1 else ''
    return {
        'ptr': str(data.get('hostname') or '').strip(),
        'country_code': str(data.get('country') or '').strip().upper(),
        'region': str(data.get('region') or '').strip(),
        'city': str(data.get('city') or '').strip(),
        'postal': str(data.get('postal') or '').strip(),
        'latitude': lat,
        'longitude': lon,
        'timezone': str(data.get('timezone') or '').strip(),
        'asn': asn,
        'org': org,
    }


def _extract_vcard_field(vcard_array, field_name):
    """Extract first non-empty string value for a vCard field (e.g. 'fn', 'email')."""
    if not isinstance(vcard_array, list) or len(vcard_array) < 2:
        return ''
    entries = vcard_array[1]
    if not isinstance(entries, list):
        return ''
    for item in entries:
        if isinstance(item, list) and len(item) >= 4 and str(item[0]).lower() == field_name:
            val = item[3]
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list):
                joined = ' '.join(str(x).strip() for x in val if x).strip()
                if joined:
                    return joined
    return ''


def _walk_rdap_entities(entities):
    """Recursively inspect RDAP entities for registrant org and abuse email."""
    org_name = ''
    abuse_email = ''
    if not isinstance(entities, list):
        return org_name, abuse_email
    for ent in entities:
        if not isinstance(ent, dict):
            continue
        roles = {str(r).lower() for r in (ent.get('roles') or ())}
        vcard = ent.get('vcardArray')
        fn = _extract_vcard_field(vcard, 'fn')
        email = _extract_vcard_field(vcard, 'email')
        if 'abuse' in roles and email and not abuse_email:
            abuse_email = email
        if ('registrant' in roles or 'administrative' in roles) and fn and not org_name:
            org_name = fn
        if not org_name and fn and 'abuse' not in roles:
            org_name = fn
        if ent.get('entities'):
            sub_org, sub_abuse = _walk_rdap_entities(ent.get('entities'))
            if not abuse_email and sub_abuse:
                abuse_email = sub_abuse
            if not org_name and sub_org:
                org_name = sub_org
    return org_name, abuse_email


def _detect_rir(data):
    candidates = []
    if data.get('port43'):
        candidates.append(str(data['port43']).lower())
    for link in (data.get('links') or ()):
        if isinstance(link, dict) and link.get('href'):
            candidates.append(str(link['href']).lower())
    blob = ' '.join(candidates)
    if 'lacnic' in blob or 'registro.br' in blob:
        return 'LACNIC / NIC.br' if 'registro.br' in blob else 'LACNIC'
    if 'arin' in blob:
        return 'ARIN'
    if 'ripe' in blob:
        return 'RIPE NCC'
    if 'apnic' in blob:
        return 'APNIC'
    if 'afrinic' in blob:
        return 'AFRINIC'
    return ''


def parse_rdap_payload(data):
    """Parse authoritative RDAP JSON (RFC 9083) into flat network ownership fields."""
    if not isinstance(data, dict):
        return None
    cidrs = []
    for item in (data.get('cidr0_cidrs') or ()):
        if not isinstance(item, dict):
            continue
        prefix = item.get('v4prefix') or item.get('v6prefix')
        length = item.get('length')
        if prefix is not None and length is not None:
            cidrs.append(f'{prefix}/{length}')
    cidr = ', '.join(cidrs)
    if not cidr:
        start_addr = str(data.get('startAddress') or '').strip()
        end_addr = str(data.get('endAddress') or '').strip()
        if start_addr and end_addr:
            cidr = f'{start_addr} - {end_addr}'

    registered = ''
    changed = ''
    for ev in (data.get('events') or ()):
        if not isinstance(ev, dict):
            continue
        action = str(ev.get('eventAction') or '').lower()
        dt_str = str(ev.get('eventDate') or '')[:10]
        if action == 'registration' and dt_str and not registered:
            registered = dt_str
        elif action in ('last changed', 'last update of rdap database') and dt_str and not changed:
            changed = dt_str

    org_name, abuse_email = _walk_rdap_entities(data.get('entities'))

    remarks_parts = []
    for rem in (data.get('remarks') or ()):
        if not isinstance(rem, dict):
            continue
        title = str(rem.get('title') or '').strip()
        desc = ' '.join(str(x).strip() for x in (rem.get('description') or ()) if x).strip()
        piece = f'{title}: {desc}' if title and desc else (desc or title)
        if piece:
            remarks_parts.append(piece)
    remarks = ' | '.join(remarks_parts)[:240]

    return {
        'cidr': cidr,
        'net_name': str(data.get('name') or data.get('handle') or '').strip(),
        'rir': _detect_rir(data),
        'rdap_country': str(data.get('country') or '').strip().upper(),
        'rdap_org': org_name,
        'abuse_email': abuse_email,
        'rdap_registered': registered,
        'rdap_changed': changed,
        'rdap_remarks': remarks,
    }


# -- Network fetchers (HTTPS stdlib + rDNS) -----------------------------------
def default_http_get_json(url, timeout=HTTP_TIMEOUT_S):
    req = urllib.request.Request(
        url,
        headers={
            'User-Agent': USER_AGENT,
            'Accept': 'application/json, application/rdap+json',
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(262144)  # Cap response size at 256 KB
    return json.loads(raw.decode('utf-8', errors='replace'))


def default_rdns_lookup(ip):
    try:
        host, _aliases, _addrs = socket.gethostbyaddr(ip)
        return host.rstrip('.') if host and host != ip else ''
    except OSError:
        return ''


# -- Background Enricher Worker -----------------------------------------------
class IpEnricher(threading.Thread):
    """Background priority worker that enriches discovered IPs and caches results in SQLite."""

    def __init__(self, store, http_get_json=default_http_get_json, rdns_lookup=default_rdns_lookup,
                 rate_limit_s=RATE_LIMIT_S, cache_ttl_s=CACHE_TTL_S, on_updated=None,
                 log=None, wall_clock=time.time):
        super().__init__(daemon=True, name='IpEnricher')
        self.store = store
        self.http_get_json = http_get_json
        self.rdns_lookup = rdns_lookup
        self.rate_limit_s = max(0.0, float(rate_limit_s))
        self.cache_ttl_s = float(cache_ttl_s)
        self.on_updated = on_updated
        self.log = log
        self.wall_clock = wall_clock

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._heap = []  # (priority, seq, ip, force)
        self._queued = {}  # ip -> (priority, force)
        self._seq = 0
        self._paused = False
        self._stop_evt = threading.Event()
        self._last_ext_ts = 0.0

    @property
    def paused(self):
        with self._lock:
            return self._paused

    def set_paused(self, paused):
        with self._cond:
            self._paused = bool(paused)
            if not self._paused:
                self._cond.notify_all()

    def stop(self):
        self._stop_evt.set()
        with self._cond:
            self._cond.notify_all()

    def pending_count(self):
        with self._lock:
            return len(self._queued)

    def enqueue(self, ip, family=None, priority=1, force=False):
        """Queue an IP for enrichment. priority=0 is urgent (user-selected), 1 is background."""
        norm_ip, norm_fam = normalize_ip(ip)
        if not norm_ip:
            return False
        scope, scope_label = classify_ip_scope(norm_ip)
        now = self.wall_clock()
        existing = self.store.get_ip_info(norm_ip)

        if not force and existing is not None:
            status = existing.get('status', '')
            age = now - float(existing.get('updated_ts') or 0.0)
            if scope != 'public' and status == 'local':
                return False
            if status == 'complete' and age < self.cache_ttl_s:
                return False
            if status == 'error' and age < ERROR_RETRY_S:
                return False

        # Ensure an initial row exists immediately so UI knows scope/family without waiting.
        if existing is None:
            self.store.upsert_ip_info({
                'ip': norm_ip,
                'family': family or norm_fam or 'ipv4',
                'scope': scope,
                'scope_label': scope_label,
                'status': 'local' if scope != 'public' else 'pending',
                'updated_ts': 0.0,
            })

        with self._cond:
            prev = self._queued.get(norm_ip)
            if prev is not None and prev[0] <= priority and (prev[1] or not force):
                return False
            self._seq += 1
            self._queued[norm_ip] = (priority, force)
            heapq.heappush(self._heap, (priority, self._seq, norm_ip, force))
            self._cond.notify()
        return True

    def enrich_one(self, ip, force=False):
        """Synchronously enrich a single IP and save to SQLite (also callable directly in tests)."""
        norm_ip, norm_fam = normalize_ip(ip)
        if not norm_ip:
            return None
        scope, scope_label = classify_ip_scope(norm_ip)
        now = self.wall_clock()

        existing = self.store.get_ip_info(norm_ip) or {}
        result = {
            'ip': norm_ip,
            'family': norm_fam,
            'scope': scope,
            'scope_label': scope_label,
        }

        # Step 1: Reverse DNS (local & public)
        ptr = ''
        try:
            ptr = self.rdns_lookup(norm_ip) or ''
        except Exception:
            ptr = ''
        if ptr:
            result['ptr'] = ptr

        if scope != 'public':
            result['status'] = 'local'
            result['sources'] = 'local,rdns' if ptr else 'local'
            result['updated_ts'] = now
            self.store.upsert_ip_info(result)
            self._notify(norm_ip)
            return result

        # Step 2: Public IP — GeoIP HTTPS (ipwho.is, fallback ipinfo.io) + RDAP HTTPS (rdap.org)
        sources = []
        if ptr:
            sources.append('rdns')

        quoted_ip = urllib.parse.quote(norm_ip, safe=':')
        geo_ok = False
        try:
            raw_geo = self.http_get_json(f'https://ipwho.is/{quoted_ip}')
            parsed_geo = parse_ipwhois_payload(raw_geo)
            if parsed_geo:
                result.update({k: v for k, v in parsed_geo.items() if v is not None and v != ''})
                sources.append('ipwho.is')
                geo_ok = True
        except Exception:
            geo_ok = False

        if not geo_ok:
            try:
                raw_fb = self.http_get_json(f'https://ipinfo.io/{quoted_ip}/json')
                parsed_fb = parse_ipinfo_payload(raw_fb)
                if parsed_fb:
                    for k, v in parsed_fb.items():
                        if v is not None and v != '' and not result.get(k):
                            result[k] = v
                    sources.append('ipinfo.io')
                    geo_ok = True
            except Exception:
                pass

        # Step 3: Official RDAP (authoritative CIDR, NetName, RIR, Abuse, dates)
        rdap_ok = False
        need_rdap = force or (now - float(existing.get('rdap_updated_ts') or 0.0)) >= self.cache_ttl_s
        if need_rdap:
            try:
                raw_rdap = self.http_get_json(f'https://rdap.org/ip/{quoted_ip}')
                parsed_rdap = parse_rdap_payload(raw_rdap)
                if parsed_rdap:
                    rdap_org = parsed_rdap.pop('rdap_org', '')
                    for k, v in parsed_rdap.items():
                        if v:
                            result[k] = v
                    if rdap_org and not result.get('org'):
                        result['org'] = rdap_org
                    result['rdap_updated_ts'] = now
                    sources.append('rdap')
                    rdap_ok = True
            except Exception:
                rdap_ok = False
        else:
            rdap_ok = True

        result['sources'] = ','.join(sources)
        result['updated_ts'] = now
        if geo_ok and rdap_ok:
            result['status'] = 'complete'
        elif geo_ok or rdap_ok or ptr:
            result['status'] = 'partial'
        else:
            result['status'] = 'error'

        self.store.upsert_ip_info(result)
        self._notify(norm_ip)
        return result

    def _notify(self, ip):
        if self.on_updated is not None:
            try:
                self.on_updated(ip)
            except Exception:
                pass

    def run(self):
        while not self._stop_evt.is_set():
            item = None
            with self._cond:
                while not self._stop_evt.is_set() and (self._paused or not self._heap):
                    self._cond.wait(timeout=1.0)
                if self._stop_evt.is_set():
                    break
                if self._heap:
                    prio, _seq, ip, force = heapq.heappop(self._heap)
                    cur = self._queued.get(ip)
                    if cur is not None and cur == (prio, force):
                        del self._queued[ip]
                    item = (ip, force)
            if item is None:
                continue
            ip, force = item
            scope, _ = classify_ip_scope(ip)
            if scope == 'public' and self.rate_limit_s > 0:
                elapsed = time.monotonic() - self._last_ext_ts
                if elapsed < self.rate_limit_s:
                    self._stop_evt.wait(self.rate_limit_s - elapsed)
                    if self._stop_evt.is_set():
                        break
                self._last_ext_ts = time.monotonic()
            try:
                self.enrich_one(ip, force=force)
            except Exception as exc:
                if self.log:
                    self.log(f'ip enricher error ({ip}): {exc}')
