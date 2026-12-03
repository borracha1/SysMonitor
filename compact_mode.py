"""Configurable taskbar compact-mode visibility, independent of GUI/Win32."""
import configparser

from ping_config import save_settings

SECTION = 'compact_mode'
COLUMNS = ('net', 'ping', 'hw', 'mem', 'disk')
ITEMS = ('net', 'net_split', 'ping', 'hw', 'mem', 'disk')
DEFAULT_COMPACT = {
    'net': True,
    'net_split': True,
    'ping': True,
    'hw': True,
    'mem': False,
    'disk': False,
}

_TRUE = {'1', 'true', 'yes', 'on'}
_FALSE = {'0', 'false', 'no', 'off'}


def _parse_bool(value, default):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
    return default


def validate_compact_mode(values):
    """Validate and normalize a compact-mode dict; requires at least one visible column."""
    result = {}
    for key in ITEMS:
        raw = values.get(key, DEFAULT_COMPACT[key]) if isinstance(values, dict) else DEFAULT_COMPACT[key]
        result[key] = _parse_bool(raw, DEFAULT_COMPACT[key])
    if not result['net']:
        result['net_split'] = False
    if not any(result[col] for col in COLUMNS):
        raise ValueError('Selecione pelo menos um item para o modo compacto.')
    return result


def load_compact_mode(cfg):
    """Load [compact_mode] from ConfigParser, falling back cleanly per invalid key."""
    if not isinstance(cfg, configparser.ConfigParser) or not cfg.has_section(SECTION):
        return dict(DEFAULT_COMPACT)
    section = cfg[SECTION]
    candidate = {key: _parse_bool(section.get(key), DEFAULT_COMPACT[key]) for key in ITEMS}
    if not candidate['net']:
        candidate['net_split'] = False
    if not any(candidate[col] for col in COLUMNS):
        return dict(DEFAULT_COMPACT)
    return candidate


def compact_settings(values):
    validated = validate_compact_mode(values)
    return {key: 'true' if validated[key] else 'false' for key in ITEMS}


def save_compact_mode(path, cfg, values):
    """Atomically persist [compact_mode] and update the shared ConfigParser on success."""
    validated = validate_compact_mode(values)
    settings = {key: 'true' if validated[key] else 'false' for key in ITEMS}
    save_settings(path, SECTION, settings)
    if cfg is not None:
        if not cfg.has_section(SECTION):
            cfg.add_section(SECTION)
        cfg[SECTION].update(settings)
    return validated


def visible_for_level(level, compact, *, net_available, ping_enabled, disk_enabled):
    """Return which columns (and net_split) are shown at a given taskbar space level.

    Level 0: full widget (every enabled column + v4/v6 split when available).
    Level 1: user's chosen compact selection (keeps v4/v6 split if checked).
    Level 2: emergency compact fallback — same columns as level 1, collapsing
             v4/v6 split to totals if level 1 still does not fit.
    """
    net_available = bool(net_available)
    ping_enabled = bool(ping_enabled)
    disk_enabled = bool(disk_enabled)
    if level <= 0:
        return {
            'net': True,
            'net_split': net_available,
            'ping': ping_enabled,
            'hw': True,
            'mem': True,
            'disk': disk_enabled,
        }
    keep_split = (
        level == 1
        and net_available
        and bool(compact.get('net', True))
        and bool(compact.get('net_split', True))
    )
    vis = {
        'net': bool(compact.get('net', True)),
        'net_split': keep_split,
        'ping': bool(ping_enabled and compact.get('ping', True)),
        'hw': bool(compact.get('hw', True)),
        'mem': bool(compact.get('mem', False)),
        'disk': bool(disk_enabled and compact.get('disk', False)),
    }
    if not any(vis[col] for col in COLUMNS):
        vis['net'] = True
        vis['net_split'] = bool(level == 1 and net_available and compact.get('net_split', True))
    return vis
