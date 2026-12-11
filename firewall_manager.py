"""Windows Firewall rule manager for SysMonitor (IP & process blocking/disabling).

Security & architecture:
- Strictly scoped to rules prefixed with 'SysMonitor Block ' — never touches any
  other Windows Firewall rule.
- Strict allowlist validation on every IP (canonical ipaddress only; rejects
  wildcards, subnets, unspecified 0.0.0.0/::), executable path (absolute .exe,
  no control/shell characters), and rule name.
- All netsh invocations pass argv lists with shell=False (zero command injection).
- Reading rules uses HNetCfg.FwPolicy2 COM (locale-independent, works without
  elevation) via comtypes when present or a constant PowerShell COM snippet.
- Writing rules (block, disable, enable, delete) prefers the authenticated
  local elevated helper (POST 127.0.0.1:18573/firewall with per-session token),
  and automatically falls back to a single UAC-elevated one-shot invocation
  (--firewall-apply) when the helper is unavailable.
"""
import ctypes
from ctypes import wintypes
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request

from app_paths import data_dir

RULE_PREFIX = 'SysMonitor Block '
RULE_GROUP = 'SysMonitor Firewall'
DEFAULT_FW_URL = 'http://127.0.0.1:18573/firewall'
TOKEN_FILENAME = 'helper-fw.token'

_FORBIDDEN_CHARS = set('\r\n\0"\'|&;<>=`')
_WIN_ABS_RE = re.compile(r'^[A-Za-z]:\\')
_SAFE_NAME_RE = re.compile(r'[^A-Za-z0-9._ \-]+')

# Sensitive targets that warrant an explicit safety confirmation in the UI
SENSITIVE_PROCESSES = frozenset({
    'system', 'svchost.exe', 'lsass.exe', 'csrss.exe', 'services.exe',
    'wininit.exe', 'winlogon.exe', 'smss.exe', 'explorer.exe', 'dwm.exe',
    'dns.exe', 'spoolsv.exe', 'taskhostw.exe', 'runtimebroker.exe',
    'sysmonitor.exe', 'sysmonitor-bandeja.exe', 'sysmonitor-diskio.exe',
})
COMMON_DNS_IPS = frozenset({
    '8.8.8.8', '8.8.4.4', '1.1.1.1', '1.0.0.1', '9.9.9.9',
    '2001:4860:4860::8888', '2001:4860:4860::8844',
    '2606:4700:4700::1111', '2606:4700:4700::1001',
})

# Constant, locale-independent PowerShell COM reader (no user input interpolated)
_PS_LIST_RULES_SCRIPT = (
    "$ErrorActionPreference='Stop';"
    "$fw=New-Object -ComObject HNetCfg.FwPolicy2;"
    "$out=@();"
    "foreach($r in $fw.Rules){"
    "if($r.Name -and $r.Name.StartsWith('SysMonitor Block ')){"
    "$out+=[PSCustomObject]@{"
    "name=[string]$r.Name;"
    "enabled=[bool]$r.Enabled;"
    "direction=[int]$r.Direction;"
    "action=[int]$r.Action;"
    "remote_addresses=[string]$r.RemoteAddresses;"
    "application_name=[string]$r.ApplicationName;"
    "description=[string]$r.Description"
    "}}}"
    "if($out.Count -eq 0){'[]'}else{ConvertTo-Json -InputObject @($out) -Compress}"
)


# -- Pure validation & deterministic rule naming ------------------------------
def validate_block_ip(raw_ip):
    """Validate and canonicalize a single remote IPv4 or IPv6 address.

    Returns (canonical_ip, 'ipv4' | 'ipv6') or raises ValueError.
    """
    if not raw_ip or not isinstance(raw_ip, str):
        raise ValueError('IP inválido ou vazio.')
    text = raw_ip.strip()
    if text.startswith('[') and text.endswith(']'):
        text = text[1:-1].strip()
    if '%' in text:
        text = text.split('%', 1)[0]
    if any(ch in text for ch in _FORBIDDEN_CHARS) or '/' in text or ',' in text or '*' in text:
        raise ValueError(f'IP inválido: {raw_ip!r}')
    try:
        addr = ipaddress.ip_address(text)
    except ValueError as exc:
        raise ValueError(f'Endereço IP inválido: {raw_ip!r}') from exc
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_unspecified or addr.is_multicast:
        raise ValueError(f'Não é permitido bloquear endereço especial: {addr}')
    fam = 'ipv4' if isinstance(addr, ipaddress.IPv4Address) else 'ipv6'
    return str(addr), fam


def validate_block_program(raw_path, require_exists=False):
    """Validate and normalize an absolute Windows .exe path for a firewall rule."""
    if not raw_path or not isinstance(raw_path, str):
        raise ValueError('Caminho do executável vazio.')
    text = raw_path.strip()
    if len(text) > 260:
        raise ValueError('Caminho do executável excede o limite de 260 caracteres.')
    if any(ch in text for ch in _FORBIDDEN_CHARS):
        raise ValueError('Caminho do executável contém caracteres não permitidos.')
    norm = os.path.normpath(text)
    if not (_WIN_ABS_RE.match(norm) or (os.name == 'nt' and os.path.isabs(norm))):
        raise ValueError(f'Caminho deve ser absoluto (ex.: C:\\...\\app.exe): {raw_path!r}')
    if not norm.lower().endswith('.exe'):
        raise ValueError('Apenas executáveis (.exe) podem ser bloqueados por programa.')
    if require_exists and not os.path.isfile(norm):
        raise ValueError(f'Executável não encontrado no disco: {norm}')
    return norm


def validate_rule_name(name):
    """Validate that a firewall rule name belongs strictly to SysMonitor."""
    if not name or not isinstance(name, str):
        raise ValueError('Nome de regra vazio.')
    text = name.strip()
    if not text.startswith(RULE_PREFIX):
        raise ValueError('Operação bloqueada: regra não pertence ao SysMonitor.')
    if len(text) > 220 or any(ch in text for ch in _FORBIDDEN_CHARS):
        raise ValueError('Nome de regra inválido.')
    return text


def _safe_exe_basename(exe_path):
    base = os.path.basename(exe_path.replace('/', '\\'))
    cleaned = _SAFE_NAME_RE.sub('_', base).strip() or 'app.exe'
    return cleaned[:64]


def ip_rule_pair_names(ip_str):
    """Return (out_name, in_name, description) for a canonical IP."""
    ip, _fam = validate_block_ip(ip_str)
    base = f'{RULE_PREFIX}IP {ip}'
    desc = f'SysMonitor block IP {ip}'[:255]
    return f'{base} [OUT]', f'{base} [IN]', desc


def app_rule_pair_names(exe_path):
    """Return (out_name, in_name, description, display_name) for an executable path."""
    norm = validate_block_program(exe_path, require_exists=False)
    disp = _safe_exe_basename(norm)
    digest = hashlib.sha256(norm.lower().encode('utf-8')).hexdigest()[:8]
    base = f'{RULE_PREFIX}App {disp} [{digest}]'
    desc = f'SysMonitor block App {disp} - {norm}'[:255]
    return f'{base} [OUT]', f'{base} [IN]', desc, disp


def assess_target_risk(kind, target):
    """Return (is_risky, warning_text) for UI confirmation prompts."""
    if kind == 'app':
        base = os.path.basename(str(target or '').replace('/', '\\')).lower()
        if base in SENSITIVE_PROCESSES:
            return True, (
                f'ATENÇÃO: "{base}" é um processo essencial do sistema ou do próprio SysMonitor.\n'
                'Bloqueá-lo pode derrubar a internet, serviços do Windows ou o monitoramento.'
            )
        return False, ''
    if kind == 'ip':
        try:
            ip, _fam = validate_block_ip(str(target or ''))
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False, ''
        if addr.is_loopback:
            return True, (
                f'ATENÇÃO: {ip} é um endereço de loopback (este próprio PC).\n'
                'Bloquear loopback pode quebrar aplicativos locais e o próprio SysMonitor.'
            )
        if addr.is_private or addr.is_link_local:
            return True, (
                f'ATENÇÃO: {ip} é um endereço da sua rede local (LAN).\n'
                'Pode ser o seu roteador, DNS local, impressora ou outro dispositivo da casa.'
            )
        if ip in COMMON_DNS_IPS:
            return True, (
                f'ATENÇÃO: {ip} é um servidor DNS público conhecido.\n'
                'Bloqueá-lo pode afetar a resolução de nomes ou o teste de latência.'
            )
    return False, ''


# -- Pure netsh command builder & rule aggregation ----------------------------
def build_netsh_commands(op, payload, require_exists=True):
    """Build safe argv lists for netsh.exe. Returns list of (cmd_argv, ignore_errors_bool)."""
    if not isinstance(payload, dict):
        raise ValueError('Payload inválido.')
    cmds = []

    if op == 'block_ip':
        ip, _fam = validate_block_ip(payload.get('ip'))
        enabled = bool(payload.get('enabled', True))
        en_str = 'yes' if enabled else 'no'
        out_name, in_name, desc = ip_rule_pair_names(ip)
        for rn in (out_name, in_name):
            cmds.append((['netsh.exe', 'advfirewall', 'firewall', 'delete', 'rule', f'name={rn}'], True))
        cmds.append(([
            'netsh.exe', 'advfirewall', 'firewall', 'add', 'rule',
            f'name={out_name}', 'dir=out', 'action=block', f'remoteip={ip}',
            'profile=any', f'enable={en_str}', f'description={desc}',
        ], False))
        cmds.append(([
            'netsh.exe', 'advfirewall', 'firewall', 'add', 'rule',
            f'name={in_name}', 'dir=in', 'action=block', f'remoteip={ip}',
            'profile=any', f'enable={en_str}', f'description={desc}',
        ], False))
        return cmds

    if op == 'block_app':
        exe_path = validate_block_program(payload.get('program'), require_exists=require_exists)
        enabled = bool(payload.get('enabled', True))
        en_str = 'yes' if enabled else 'no'
        out_name, in_name, desc, _disp = app_rule_pair_names(exe_path)
        for rn in (out_name, in_name):
            cmds.append((['netsh.exe', 'advfirewall', 'firewall', 'delete', 'rule', f'name={rn}'], True))
        cmds.append(([
            'netsh.exe', 'advfirewall', 'firewall', 'add', 'rule',
            f'name={out_name}', 'dir=out', 'action=block', f'program={exe_path}',
            'profile=any', f'enable={en_str}', f'description={desc}',
        ], False))
        cmds.append(([
            'netsh.exe', 'advfirewall', 'firewall', 'add', 'rule',
            f'name={in_name}', 'dir=in', 'action=block', f'program={exe_path}',
            'profile=any', f'enable={en_str}', f'description={desc}',
        ], False))
        return cmds

    if op == 'set_enabled':
        names = payload.get('rule_names')
        if not isinstance(names, list) or not names or len(names) > 10:
            raise ValueError('Lista de regras inválida.')
        en_str = 'yes' if bool(payload.get('enabled')) else 'no'
        for raw_n in names:
            rn = validate_rule_name(raw_n)
            cmds.append(([
                'netsh.exe', 'advfirewall', 'firewall', 'set', 'rule',
                f'name={rn}', 'new', f'enable={en_str}',
            ], False))
        return cmds

    if op == 'delete':
        names = payload.get('rule_names')
        if not isinstance(names, list) or not names or len(names) > 10:
            raise ValueError('Lista de regras inválida.')
        for raw_n in names:
            rn = validate_rule_name(raw_n)
            cmds.append(([
                'netsh.exe', 'advfirewall', 'firewall', 'delete', 'rule',
                f'name={rn}',
            ], False))
        return cmds

    raise ValueError(f'Operação de firewall não suportada: {op!r}')


def _parse_desc_meta(desc):
    meta = {}
    if not desc or not isinstance(desc, str):
        return meta
    if desc.startswith('SysMonitor block IP '):
        meta['kind'] = 'ip'
        meta['target'] = desc[len('SysMonitor block IP '):].strip()
        return meta
    if desc.startswith('SysMonitor block App '):
        rest = desc[len('SysMonitor block App '):].strip()
        meta['kind'] = 'app'
        if ' - ' in rest:
            name_part, target_part = rest.split(' - ', 1)
            meta['name'] = name_part.strip()
            meta['target'] = target_part.strip()
        else:
            meta['name'] = rest
        return meta
    for part in desc.split('|'):
        if '=' in part:
            k, v = part.split('=', 1)
            meta[k.strip()] = v.strip()
    return meta


def _strip_dir_suffix(name):
    for suffix in (' [OUT]', ' [IN]'):
        if name.endswith(suffix):
            return name[:-len(suffix)], suffix.strip(' []').lower()
    return name, ''


def aggregate_raw_rules(raw_rules):
    """Group individual Windows Firewall [OUT]/[IN] rules into logical SysMonitor rules."""
    grouped = {}
    for r in (raw_rules or ()):
        if not isinstance(r, dict):
            continue
        name = str(r.get('name') or '').strip()
        if not name.startswith(RULE_PREFIX):
            continue
        enabled = bool(r.get('enabled'))
        direction = int(r.get('direction') or 0)  # 1=IN, 2=OUT
        desc = str(r.get('description') or '').strip()
        meta = _parse_desc_meta(desc)
        base_name, suffix_dir = _strip_dir_suffix(name)

        kind = meta.get('kind')
        target = meta.get('target', '')
        display = meta.get('name', '')

        if not kind:
            if base_name.startswith(f'{RULE_PREFIX}IP '):
                kind = 'ip'
                target = base_name[len(f'{RULE_PREFIX}IP '):].strip()
            elif base_name.startswith(f'{RULE_PREFIX}App '):
                kind = 'app'
                target = str(r.get('application_name') or '').strip()
            else:
                continue

        if kind == 'ip':
            raw_addr = target or str(r.get('remote_addresses') or '').split('/', 1)[0].split(',', 1)[0]
            try:
                target, _fam = validate_block_ip(raw_addr)
            except ValueError:
                continue
            display = target
            key = f'ip:{target}'
        elif kind == 'app':
            app_path = str(r.get('application_name') or '').strip() or target
            if not app_path:
                continue
            target = os.path.normpath(app_path)
            display = display or os.path.basename(target.replace('/', '\\'))
            key = f'app:{target.lower()}'
        else:
            continue

        entry = grouped.get(key)
        if entry is None:
            entry = {
                'id': key,
                'kind': kind,
                'target': target,
                'display': display,
                'enabled': False,
                'out_enabled': False,
                'in_enabled': False,
                'rule_names': [],
                'description': desc,
            }
            grouped[key] = entry
        if name not in entry['rule_names']:
            entry['rule_names'].append(name)
        is_out = (direction == 2) or (direction == 0 and suffix_dir == 'out')
        is_in = (direction == 1) or (direction == 0 and suffix_dir == 'in')
        if is_out and enabled:
            entry['out_enabled'] = True
        if is_in and enabled:
            entry['in_enabled'] = True
        if enabled:
            entry['enabled'] = True

    result = list(grouped.values())
    for item in result:
        item['rule_names'].sort()
    result.sort(key=lambda x: (0 if x['enabled'] else 1, x['kind'], x['display'].lower()))
    return result


def index_rules_for_ui(rules):
    """Build O(1) lookup indexes: (by_ip, by_app_path_lower, by_app_name_lower)."""
    by_ip = {}
    by_app_path = {}
    by_app_name = {}
    for r in (rules or ()):
        if r.get('kind') == 'ip':
            by_ip[r['target']] = r
        elif r.get('kind') == 'app':
            p_low = r['target'].lower()
            by_app_path[p_low] = r
            name_low = os.path.basename(r['target'].replace('/', '\\')).lower()
            prev = by_app_name.get(name_low)
            if prev is None or (r['enabled'] and not prev['enabled']):
                by_app_name[name_low] = r
    return by_ip, by_app_path, by_app_name


def row_firewall_status(row, by_ip, by_app_path, by_app_name):
    """Return (status_code, label, ip_rule, app_rules_list) for a connection report row.

    status_code: 'blocked' | 'disabled' | 'none'
    """
    ip_rule = by_ip.get(row.get('ip'))
    app_rules = []
    seen_ids = set()
    proc_paths = row.get('proc_paths') or {}
    for pname in row.get('procs') or ():
        p_path = proc_paths.get(pname) or proc_paths.get(pname.lower())
        match = None
        if p_path:
            match = by_app_path.get(os.path.normpath(p_path).lower())
        if match is None:
            match = by_app_name.get(pname.lower())
        if match is not None and match['id'] not in seen_ids:
            seen_ids.add(match['id'])
            app_rules.append(match)

    ip_on = bool(ip_rule and ip_rule.get('enabled'))
    app_on = any(r.get('enabled') for r in app_rules)
    ip_off = bool(ip_rule and not ip_rule.get('enabled'))
    app_off = any(not r.get('enabled') for r in app_rules)

    if ip_on and app_on:
        return 'blocked', '⛔ IP + App', ip_rule, app_rules
    if ip_on:
        return 'blocked', '⛔ IP', ip_rule, app_rules
    if app_on:
        return 'blocked', '⛔ App', ip_rule, app_rules
    if ip_off or app_off:
        return 'disabled', '⏸ Desab.', ip_rule, app_rules
    return 'none', '--', ip_rule, app_rules


# -- Low-level Windows execution & COM reading --------------------------------
def _creationflags():
    return 0x08000000 if os.name == 'nt' else 0  # CREATE_NO_WINDOW


def _default_subprocess_runner(argv, timeout=10.0):
    res = subprocess.run(
        argv,
        capture_output=True,
        timeout=timeout,
        shell=False,
        creationflags=_creationflags(),
    )
    out = (res.stdout or b'').decode('mbcs', errors='replace').strip()
    err = (res.stderr or b'').decode('mbcs', errors='replace').strip()
    return res.returncode, out, err


def read_rules_via_com():
    """Fast, in-process locale-independent rule reader using HNetCfg.FwPolicy2 via comtypes."""
    import comtypes
    import comtypes.client
    comtypes.CoInitialize()
    try:
        fw = comtypes.client.CreateObject('HNetCfg.FwPolicy2')
        raw = []
        for rule in fw.Rules:
            try:
                name = str(rule.Name or '')
                if not name.startswith(RULE_PREFIX):
                    continue
                raw.append({
                    'name': name,
                    'enabled': bool(rule.Enabled),
                    'direction': int(rule.Direction),
                    'action': int(rule.Action),
                    'remote_addresses': str(rule.RemoteAddresses or ''),
                    'application_name': str(rule.ApplicationName or ''),
                    'description': str(rule.Description or ''),
                })
            except Exception:
                continue
        return raw
    finally:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass


def read_rules_via_powershell(timeout=8.0):
    """Locale-independent fallback reader using Windows PowerShell COM (no external deps)."""
    res = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', _PS_LIST_RULES_SCRIPT],
        capture_output=True,
        timeout=timeout,
        shell=False,
        creationflags=_creationflags(),
    )
    if res.returncode != 0:
        err = (res.stderr or b'').decode('mbcs', errors='replace').strip()
        raise RuntimeError(err or f'PowerShell exit {res.returncode}')
    raw_txt = (res.stdout or b'').decode('utf-8', errors='replace').strip()
    if not raw_txt:
        return []
    parsed = json.loads(raw_txt)
    if isinstance(parsed, dict):
        return [parsed]
    return parsed if isinstance(parsed, list) else []


def list_sysmonitor_rules(com_reader=None, ps_runner=None):
    """Read and aggregate all SysMonitor rules from Windows Firewall (unprivileged)."""
    if com_reader is not None:
        try:
            return aggregate_raw_rules(com_reader())
        except Exception:
            pass
    else:
        try:
            return aggregate_raw_rules(read_rules_via_com())
        except Exception:
            pass

    reader = ps_runner or read_rules_via_powershell
    try:
        return aggregate_raw_rules(reader())
    except Exception:
        return []


def execute_firewall_op_elevated(op, payload, runner=None, require_exists=True):
    """Execute a validated firewall mutation using netsh.exe (must run elevated)."""
    if op == 'list':
        return {'ok': True, 'rules': list_sysmonitor_rules()}
    try:
        cmds = build_netsh_commands(op, payload or {}, require_exists=require_exists)
    except ValueError as exc:
        return {'ok': False, 'error': str(exc)}

    run_fn = runner or _default_subprocess_runner
    for argv, ignore_err in cmds:
        try:
            rc, out, err = run_fn(argv)
        except Exception as exc:
            if ignore_err:
                continue
            return {'ok': False, 'error': f'Falha ao executar netsh: {exc}'}
        if rc != 0 and not ignore_err:
            raw_detail = err or out or f'código {rc}'
            # Strip netsh's verbose Usage/Uso help block if present so dialogs stay readable.
            for marker in ('\nUsage:', '\r\nUsage:', '\nUso:', '\r\nUso:'):
                if marker in raw_detail:
                    raw_detail = raw_detail.split(marker, 1)[0].strip()
                    break
            return {'ok': False, 'error': f'Firewall do Windows recusou a operação: {raw_detail}'}

    return {'ok': True, 'op': op}


# -- Helper token & HTTP client (bypasses system HTTP proxy on loopback) ------
def firewall_token_path():
    return Path(data_dir()) / TOKEN_FILENAME


def _loopback_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post_helper_firewall(op, payload, url=DEFAULT_FW_URL, token_path=None, timeout=8.0):
    """Send an authenticated firewall operation to the elevated loopback helper.

    Returns (handled: bool, result_dict). handled=False means the helper is absent,
    outdated, or unreachable, so the caller should fall back to UAC elevation.
    """
    tpath = Path(token_path) if token_path is not None else firewall_token_path()
    try:
        token = tpath.read_text(encoding='utf-8').strip()
    except OSError:
        return False, {'ok': False, 'error': 'Token do helper indisponível.'}
    if not token:
        return False, {'ok': False, 'error': 'Token vazio.'}

    body = json.dumps({'op': op, 'payload': payload or {}}).encode('utf-8')
    req = urllib.request.Request(
        url,
        data=body,
        method='POST',
        headers={
            'Content-Type': 'application/json; charset=utf-8',
            'X-SysMonitor-Token': token,
        },
    )
    try:
        with _loopback_opener().open(req, timeout=timeout) as resp:
            data = json.loads(resp.read(65536).decode('utf-8', errors='replace'))
        if isinstance(data, dict):
            return True, data
        return False, {'ok': False, 'error': 'Resposta inválida do helper.'}
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404, 405):
            return False, {'ok': False, 'error': f'Helper HTTP {exc.code}'}
        try:
            data = json.loads(exc.read(4096).decode('utf-8', errors='replace'))
            if isinstance(data, dict):
                return True, data
        except Exception:
            pass
        return True, {'ok': False, 'error': f'Erro do helper (HTTP {exc.code})'}
    except Exception:
        return False, {'ok': False, 'error': 'Helper ETW/Firewall não está ativo.'}


# -- Single-prompt UAC fallback via ShellExecuteExW ---------------------------
class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ('cbSize', wintypes.DWORD),
        ('fMask', wintypes.ULONG),
        ('hwnd', wintypes.HWND),
        ('lpVerb', wintypes.LPCWSTR),
        ('lpFile', wintypes.LPCWSTR),
        ('lpParameters', wintypes.LPCWSTR),
        ('lpDirectory', wintypes.LPCWSTR),
        ('nShow', ctypes.c_int),
        ('hInstApp', wintypes.HINSTANCE),
        ('lpIDList', ctypes.c_void_p),
        ('lpClass', wintypes.LPCWSTR),
        ('hkeyClass', wintypes.HKEY),
        ('dwHotKey', wintypes.DWORD),
        ('hIconOrMonitor', wintypes.HANDLE),
        ('hProcess', wintypes.HANDLE),
    ]


_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_WAIT_OBJECT_0 = 0x00000000
_ERROR_CANCELLED = 1223


def _uac_helper_command(req_path, res_path):
    """Return (executable, parameters_str, working_dir) for --firewall-apply."""
    if getattr(sys, 'frozen', False):
        app_dir = os.path.dirname(sys.executable)
        exe = os.path.join(app_dir, 'SysMonitor-DiskIO.exe')
        if not os.path.exists(exe):
            exe = sys.executable
        params = f'--firewall-apply "{req_path}" "{res_path}"'
        return exe, params, app_dir
    app_dir = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(app_dir, 'disk_etw_main.py')
    params = f'"{script}" --firewall-apply "{req_path}" "{res_path}"'
    return sys.executable, params, app_dir


def apply_via_uac(op, payload, timeout_ms=30000):
    """Run one firewall operation with a single UAC prompt and wait for its JSON result."""
    if os.name != 'nt':
        return {'ok': False, 'error': 'Firewall do Windows disponível apenas no Windows.'}
    work_dir = Path(data_dir())
    work_dir.mkdir(parents=True, exist_ok=True)
    req_fd, req_path = tempfile.mkstemp(prefix='fw-req-', suffix='.json', dir=str(work_dir))
    res_fd, res_path = tempfile.mkstemp(prefix='fw-res-', suffix='.json', dir=str(work_dir))
    os.close(res_fd)
    try:
        with os.fdopen(req_fd, 'w', encoding='utf-8') as fh:
            json.dump({'op': op, 'payload': payload or {}}, fh)
        exe, params, cwd = _uac_helper_command(req_path, res_path)
        sei = _SHELLEXECUTEINFOW()
        sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
        sei.fMask = _SEE_MASK_NOCLOSEPROCESS
        sei.lpVerb = 'runas'
        sei.lpFile = exe
        sei.lpParameters = params
        sei.lpDirectory = cwd
        sei.nShow = 0  # SW_HIDE

        shell32 = ctypes.WinDLL('shell32', use_last_error=True)
        shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
        shell32.ShellExecuteExW.restype = wintypes.BOOL
        if not shell32.ShellExecuteExW(ctypes.byref(sei)):
            err = ctypes.get_last_error()
            if err == _ERROR_CANCELLED:
                return {'ok': False, 'cancelled': True, 'error': 'Autorização de administrador cancelada.'}
            return {'ok': False, 'error': f'Não foi possível solicitar permissão de administrador (erro {err}).'}

        if sei.hProcess:
            k32 = ctypes.WinDLL('kernel32', use_last_error=True)
            k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k32.WaitForSingleObject.restype = wintypes.DWORD
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            try:
                wait_rc = k32.WaitForSingleObject(sei.hProcess, int(timeout_ms))
            finally:
                k32.CloseHandle(sei.hProcess)
            if wait_rc != _WAIT_OBJECT_0:
                return {'ok': False, 'error': 'Tempo esgotado aguardando a atualização do Firewall.'}

        if os.path.exists(res_path) and os.path.getsize(res_path) > 0:
            with open(res_path, 'r', encoding='utf-8') as fh:
                return json.load(fh)
        return {'ok': False, 'error': 'O processo elevado encerrou sem retornar resultado.'}
    except Exception as exc:
        return {'ok': False, 'error': f'Falha ao aplicar regra via UAC: {exc}'}
    finally:
        for p in (req_path, res_path):
            try:
                os.unlink(p)
            except OSError:
                pass


def run_firewall_cli_apply(req_path, res_path):
    """CLI handler for `SysMonitor-DiskIO.exe --firewall-apply <req_json> <res_json>`."""
    try:
        with open(req_path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            result = {'ok': False, 'error': 'Requisição inválida.'}
        else:
            result = execute_firewall_op_elevated(data.get('op'), data.get('payload'))
    except Exception as exc:
        result = {'ok': False, 'error': str(exc)}
    try:
        with open(res_path, 'w', encoding='utf-8') as fh:
            json.dump(result, fh)
    except OSError:
        return 1
    return 0 if result.get('ok') else 1


# -- Process full path helper (unprivileged) ----------------------------------
def resolve_pid_exe_path(pid):
    """Resolve full .exe path for a PID without admin via psutil / QueryFullProcessImageNameW."""
    if not pid or pid in (0, 4):
        return ''
    try:
        import psutil
        exe = psutil.Process(int(pid)).exe()
        if exe:
            return os.path.normpath(exe)
    except Exception:
        pass
    if os.name == 'nt':
        try:
            k32 = ctypes.WinDLL('kernel32', use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.QueryFullProcessImageNameW.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
            ]
            k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if h:
                try:
                    buf = ctypes.create_unicode_buffer(512)
                    size = wintypes.DWORD(512)
                    if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                        return os.path.normpath(buf.value)
                finally:
                    k32.CloseHandle(h)
        except Exception:
            pass
    return ''


def find_running_exe_by_name(exe_name):
    """Search running processes for an executable matching `exe_name` (case-insensitive)."""
    target = os.path.basename(str(exe_name or '').replace('/', '\\')).lower()
    if not target:
        return ''
    try:
        import psutil
        for proc in psutil.process_iter(['pid', 'name', 'exe']):
            try:
                info = proc.info
                if (info.get('name') or '').lower() == target:
                    exe = info.get('exe') or resolve_pid_exe_path(info.get('pid'))
                    if exe:
                        return os.path.normpath(exe)
            except Exception:
                continue
    except Exception:
        pass
    return ''


# -- High-level manager used by UI --------------------------------------------
class FirewallManager:
    """Thread-safe Windows Firewall rule manager for SysMonitor UI."""

    def __init__(self, helper_post=None, uac_apply=None, rule_lister=None,
                 helper_url=DEFAULT_FW_URL, token_path=None):
        self._helper_post = helper_post or post_helper_firewall
        self._uac_apply = uac_apply or apply_via_uac
        self._rule_lister = rule_lister or list_sysmonitor_rules
        self._helper_url = helper_url
        self._token_path = token_path
        self._lock = threading.Lock()
        self._rules = []

    def rules(self):
        with self._lock:
            return list(self._rules)

    def refresh(self):
        """Reload all SysMonitor rules from Windows Firewall (tries helper, then local COM)."""
        rules = None
        handled, resp = self._helper_post(
            'list', {}, url=self._helper_url, token_path=self._token_path, timeout=2.5,
        )
        if handled and resp.get('ok') and isinstance(resp.get('rules'), list):
            rules = resp['rules']
        if rules is None:
            rules = self._rule_lister()
        with self._lock:
            self._rules = list(rules or [])
            return list(self._rules)

    def _mutate(self, op, payload):
        handled, resp = self._helper_post(
            op, payload, url=self._helper_url, token_path=self._token_path, timeout=10.0,
        )
        if not handled:
            resp = self._uac_apply(op, payload)
        if resp.get('ok'):
            self.refresh()
        return resp

    def block_ip(self, ip, enabled=True):
        try:
            canon, _fam = validate_block_ip(ip)
        except ValueError as exc:
            return {'ok': False, 'error': str(exc)}
        return self._mutate('block_ip', {'ip': canon, 'enabled': bool(enabled)})

    def block_app(self, exe_path, enabled=True):
        try:
            norm = validate_block_program(exe_path, require_exists=False)
        except ValueError as exc:
            return {'ok': False, 'error': str(exc)}
        return self._mutate('block_app', {'program': norm, 'enabled': bool(enabled)})

    def set_rule_enabled(self, rule, enabled):
        names = list(rule.get('rule_names') or []) if isinstance(rule, dict) else []
        if not names:
            return {'ok': False, 'error': 'Regra inválida.'}
        return self._mutate('set_enabled', {'rule_names': names, 'enabled': bool(enabled)})

    def delete_rule(self, rule):
        names = list(rule.get('rule_names') or []) if isinstance(rule, dict) else []
        if not names:
            return {'ok': False, 'error': 'Regra inválida.'}
        return self._mutate('delete', {'rule_names': names})
