"""Disks: activity, read/write rates and space per volume, for the widget column and the disk window.

The pure part (snapshot, alert, formatting, the window's view) has no ctypes and no Tk. The Win32
part (PDH counters, volumes, device model) is used only by DiskSource/DiskMonitor at run time.
"""
from collections import namedtuple
import json
import os
import re
import struct
import threading
import time
import urllib.request

from usage_limits import usage_color

Volume = namedtuple('Volume', 'letter label total used free')  # bytes, or None when unknown
Disk = namedtuple('Disk', 'index model active read write volumes temp', defaults=(None,))  # active 0-100|None, B/s|None, temp °C|None
DISK_TEMP_WARNING = 50.0
DISK_TEMP_HIGH = 60.0
_LHM_DISK_SENSOR = re.compile(r'^/(?:nvme|hdd|ssd)/(\d+)/')
_LHM_DISK_TEMP_EXCLUDE = ('warning', 'critical', 'limit')

_INSTANCE = re.compile(r'^(\d+)((?:\s+[A-Za-z]:)*)\s*$')


def parse_instance(name):
    """'1 D: F:' -> (1, ('D', 'F')); '_Total' or anything else -> None."""
    match = _INSTANCE.match(name or '')
    if match is None:
        return None
    letters = tuple(part[0].upper() for part in match.group(2).split())
    return int(match.group(1)), letters


def _activity(idle):
    if idle is None:
        return None
    return float(min(100.0, max(0.0, 100.0 - idle)))


def validate_drive_letter(letter):
    """Return upper-case single ASCII drive letter ('A'..'Z'), or None if invalid."""
    if isinstance(letter, str) and len(letter) == 1 and letter.isascii() and letter.isalpha():
        return letter.upper()
    return None


def _norm_model(name):
    return ' '.join((name or '').split()).lower()


def _parse_temp_value(text):
    num = (text or '').split(' ')[0].replace(',', '.')
    try:
        return float(num)
    except ValueError:
        return None


def _collect_sensors(node):
    if node.get('SensorId'):
        yield node
    for child in node.get('Children', ()):
        yield from _collect_sensors(child)


def parse_lhm_disk_temps(tree):
    """Extract main drive temperatures from an LHM data.json tree, ignoring Warning/Critical limits."""
    by_model, by_index = {}, {}
    if not isinstance(tree, dict):
        return {'by_model': by_model, 'by_index': by_index}

    def visit(node):
        children = node.get('Children') or ()
        # A drive hardware node has sensor-category children (Temperatures, Load, ...) whose
        # direct children carry /nvme/<N>/, /hdd/<N>/ or /ssd/<N>/ SensorIds.
        direct_ids = set()
        sensors = []
        for child in children:
            for sensor in child.get('Children') or ():
                match = _LHM_DISK_SENSOR.match(sensor.get('SensorId', ''))
                if match:
                    direct_ids.add(int(match.group(1)))
                    sensors.append(sensor)
        if len(direct_ids) == 1:
            disk_idx = next(iter(direct_ids))
            best_rank, best_val = 99, None
            for sensor in sensors:
                sid = sensor.get('SensorId', '')
                if '/temperature/' not in sid:
                    continue
                label = (sensor.get('Text') or '').strip()
                low = label.lower()
                if any(bad in low for bad in _LHM_DISK_TEMP_EXCLUDE):
                    continue
                val = _parse_temp_value(sensor.get('Value', ''))
                if val is None:
                    continue
                if label == 'Composite Temperature':
                    rank = 0
                elif label == 'Temperature':
                    rank = 1
                elif sid.endswith('/temperature/0'):
                    rank = 2
                else:
                    rank = 3
                if rank < best_rank:
                    best_rank, best_val = rank, val
            if best_val is not None:
                norm = _norm_model(node.get('Text', ''))
                if norm:
                    by_model[norm] = best_val
                by_index.setdefault(disk_idx, best_val)
            return
        for child in children:
            visit(child)

    visit(tree)
    return {'by_model': by_model, 'by_index': by_index}


def match_disk_temp(index, model, lhm_temps):
    """Match a physical disk to its parsed LHM temperature by model name, then index fallback."""
    if not lhm_temps:
        return None
    if 'by_model' not in lhm_temps:
        return lhm_temps.get(index)
    by_model = lhm_temps.get('by_model') or {}
    norm = _norm_model(model)
    if norm:
        if norm in by_model:
            return by_model[norm]
        partial = [val for key, val in by_model.items() if norm in key or key in norm]
        if len(partial) == 1:
            return partial[0]
        return None  # Model is known and did not match any LHM drive sensor.
    return (lhm_temps.get('by_index') or {}).get(index)


def read_lhm_disk_temps(url='http://127.0.0.1:8085/data.json', timeout=2.0):
    """Fetch disk temperatures from the local LHM web server; returns None on any failure."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            tree = json.load(resp)
        return parse_lhm_disk_temps(tree)
    except Exception:
        return None


def disk_temp_color(temp, normal, colors):
    if temp is None:
        return normal
    _, warning_color, high_color = colors
    if temp >= DISK_TEMP_HIGH:
        return high_color
    if temp >= DISK_TEMP_WARNING:
        return warning_color
    return normal


def build_snapshot(counters, volumes, models, temps=None):
    disks = []
    for instance, values in counters.items():
        parsed = parse_instance(instance)
        if parsed is None:
            continue
        index, letters = parsed
        own = tuple(volumes[letter] for letter in sorted(letters) if letter in volumes)
        if not own:
            continue
        model = models.get(index)
        temp = match_disk_temp(index, model, temps)
        disks.append(Disk(index, model, _activity(values.get('idle')),
                          values.get('read'), values.get('write'), own, temp))
    disks.sort(key=lambda disk: disk.index)
    return tuple(disks)


def alert_disks(snapshot, limits):
    """Tuple of (letter, activity) for every disk at or above Low, busiest first (ties: lower index)."""
    low = limits[0]
    items = [
        (disk.volumes[0].letter, disk.active, disk.index)
        for disk in (snapshot or ())
        if disk.active is not None and disk.active >= low and disk.volumes
    ]
    items.sort(key=lambda item: (-item[1], item[2]))
    return tuple((letter, active) for letter, active, _idx in items)


def alert_disk(snapshot, limits):
    """(letter, activity) of the busiest disk at or above Low, or None."""
    alerts = alert_disks(snapshot, limits)
    return alerts[0] if alerts else None


def _number(value):
    return f'{value:.1f}'.replace('.', ',') if value < 100 else f'{int(value + 0.5)}'


def fmt_rate(bps):
    if bps is None:
        return '--'
    if bps < 1024:
        return f'{int(bps + 0.5)} B/s'
    for unit, size in (('KB/s', 1024), ('MB/s', 1024 ** 2), ('GB/s', 1024 ** 3)):
        if bps < size * 1024 or unit == 'GB/s':
            return f'{_number(bps / size)} {unit}'


def fmt_size(size):
    if size is None:
        return '--'
    gb = size / 1024 ** 3
    if gb < 1000:
        return f'{gb:.1f}'.replace('.', ',') + ' GB'
    return f'{gb / 1024:.1f}'.replace('.', ',') + ' TB'


def space_color(percent, limits, normal, colors):
    """Space bar: High from `high`, Warning from `warning`, else Low; no reading keeps `normal`."""
    if percent is None:
        return normal
    warning, high = limits
    low_color, warning_color, high_color = colors
    return high_color if percent >= high else warning_color if percent >= warning else low_color


def disk_view(snapshot, prefs, normal):
    """What the window shows, already formatted and coloured; 'key' identifies its structure."""
    colors = prefs['colors']
    warning_lim, high_lim = prefs['disk_space']
    view = []
    for disk in snapshot or ():
        volumes = []
        for volume in disk.volumes:
            fraction = None
            if volume.total and volume.used is not None:
                fraction = max(0.0, min(1.0, volume.used / volume.total))
            percent_exact = None if fraction is None else 100.0 * fraction
            percent_int = None if percent_exact is None else round(percent_exact)
            if percent_exact is None or percent_exact < warning_lim:
                space_level, recommendation = 'none', ''
            elif percent_exact >= high_lim:
                space_level = 'high'
                recommendation = f'Espaço crítico ({percent_int}%) — libere arquivos para evitar lentidão'
            else:
                space_level = 'warning'
                recommendation = f'Quase cheio ({percent_int}%) — considere liberar espaço'
            name = f'{volume.letter}:' + (f'  {volume.label}' if volume.label else '')
            volumes.append({
                'letter': volume.letter, 'name': name, 'fraction': fraction,
                'percent': percent_int,
                'percent_text': '--' if percent_int is None else f'{percent_int}%',
                'bar_color': space_color(percent_exact, prefs['disk_space'], normal, colors),
                'space_level': space_level,
                'recommendation': recommendation,
                'space': f'{fmt_size(volume.used)} / {fmt_size(volume.total)}',
                'free': f'{fmt_size(volume.free)} livre'})
        activity_fraction = None if disk.active is None else max(0.0, min(1.0, disk.active / 100.0))
        letters = ', '.join(f'{volume.letter}:' for volume in disk.volumes)
        prefix = f'Disco {disk.index} ({letters})' if letters else f'Disco {disk.index}'
        view.append({
            'key': (disk.index, tuple(volume.letter for volume in disk.volumes)),
            'title': prefix + (f' · {disk.model}' if disk.model else ''),
            'temp_text': '' if disk.temp is None else f'{disk.temp:.0f}°C',
            'temp_color': disk_temp_color(disk.temp, normal, colors),
            'activity': '--' if disk.active is None else f'{disk.active:.0f}%',
            'activity_fraction': activity_fraction,
            'activity_color': usage_color(disk.active, prefs['disk'], normal, colors),
            'read_rate': fmt_rate(disk.read),
            'write_rate': fmt_rate(disk.write),
            'volumes': volumes})
    return view


def _disk_max_space_pct(item):
    pcts = [v['fraction'] * 100.0 for v in item.get('volumes') or () if v.get('fraction') is not None]
    return max(pcts) if pcts else None


def _disk_usage_pct(item):
    frac = item.get('activity_fraction')
    return None if frac is None else frac * 100.0


def _disk_sort_letter(item):
    vols = item.get('volumes') or ()
    letters = sorted((v.get('letter') or '').upper() for v in vols if v.get('letter'))
    return letters[0] if letters else ''


def _disk_sort_name(item):
    title = item.get('title') or ''
    if ' · ' in title:
        return title.split(' · ', 1)[1].strip().lower()
    vols = item.get('volumes') or ()
    if vols:
        return (vols[0].get('name') or vols[0].get('letter') or title).strip().lower()
    return title.strip().lower()


def filter_and_sort_disks(view, query='', min_space=None, min_usage=None, sort_by='index', descending=False):
    """Filter disk_view items by text/space%/usage% and sort by index, name, space or usage."""
    items = list(view or ())
    q = (query or '').strip().lower()
    if q:
        filtered = []
        for item in items:
            haystack = [item.get('title', '').lower()]
            for vol in item.get('volumes') or ():
                haystack.append((vol.get('name') or '').lower())
                letter = (vol.get('letter') or '').lower()
                if letter:
                    haystack.append(f'{letter}:')
            if any(q in text for text in haystack):
                filtered.append(item)
        items = filtered

    if min_space is not None:
        threshold = float(min_space)
        items = [d for d in items if (pct := _disk_max_space_pct(d)) is not None and pct >= threshold]

    if min_usage is not None:
        if min_usage == 'active':
            items = [d for d in items if (pct := _disk_usage_pct(d)) is not None and pct > 0.0]
        else:
            threshold = float(min_usage)
            items = [d for d in items if (pct := _disk_usage_pct(d)) is not None and pct >= threshold]

    if sort_by == 'letter':
        known = [d for d in items if _disk_sort_letter(d)]
        unknown = [d for d in items if not _disk_sort_letter(d)]
        known.sort(key=lambda d: (_disk_sort_letter(d), d['key'][0]), reverse=bool(descending))
        return known + unknown
    if sort_by == 'name':
        items.sort(key=lambda d: (_disk_sort_name(d), d['key'][0]), reverse=bool(descending))
        return items
    if sort_by in ('space', 'usage'):
        metric = _disk_max_space_pct if sort_by == 'space' else _disk_usage_pct
        known = [d for d in items if metric(d) is not None]
        unknown = [d for d in items if metric(d) is None]
        known.sort(key=lambda d: (-metric(d), d['key'][0]) if descending else (metric(d), d['key'][0]))
        return known + unknown

    items.sort(key=lambda d: d['key'][0], reverse=bool(descending))
    return items


def disk_summary(view, colors, normal):
    """One-line status summary for the top of the DiskWindow."""
    if not view:
        return 'Nenhum disco encontrado', normal
    highs = [v for d in view for v in d['volumes'] if v['space_level'] == 'high']
    warns = [v for d in view for v in d['volumes'] if v['space_level'] == 'warning']
    if highs:
        items = ', '.join(f"{v['letter']}: ({v['percent_text']})" for v in highs)
        return f'⚠ Espaço crítico: {items}', colors[2]
    if warns:
        items = ', '.join(f"{v['letter']}: ({v['percent_text']})" for v in warns)
        return f'⚠ Quase cheio: {items}', colors[1]
    count = len(view)
    return f'{count} disco{"" if count == 1 else "s"} · espaço saudável', normal


def scan_largest_folders(root_path, limit=6, timeout_s=10.0, max_entries=150_000, cancel=None,
                         clock=time.monotonic):
    """Sum direct subfolders of `root_path` without following symlinks; stops on timeout/cancel."""
    start = clock()
    seen = 0
    partial = False
    if cancel is not None and cancel.is_set():
        return [], True
    try:
        top_entries = list(os.scandir(root_path))
    except OSError:
        return [], False
    totals = []
    for entry in top_entries:
        if cancel is not None and cancel.is_set():
            partial = True
            break
        if clock() - start >= timeout_s or seen >= max_entries:
            partial = True
            break
        try:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        folder_size = 0
        stack = [entry.path]
        while stack:
            if cancel is not None and cancel.is_set():
                partial = True
                break
            if clock() - start >= timeout_s or seen >= max_entries:
                partial = True
                break
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for item in it:
                        seen += 1
                        if seen >= max_entries:
                            partial = True
                            break
                        try:
                            if item.is_symlink():
                                continue
                            if item.is_dir(follow_symlinks=False):
                                stack.append(item.path)
                            else:
                                folder_size += item.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
        if folder_size > 0:
            totals.append((entry.path, folder_size))
        if partial:
            break
    totals.sort(key=lambda pair: (-pair[1], pair[0].lower()))
    return totals[:limit], partial


class DiskSpaceNotifier:
    """Sends a Windows toast once per volume crossing the High space threshold (with hysteresis)."""

    def __init__(self, notifier, prefs_fn, enabled=True, hysteresis=3.0, log=lambda msg: None,
                 clock=time.monotonic):
        self.notifier = notifier
        self.prefs_fn = prefs_fn
        self.enabled = bool(enabled)
        self.hysteresis = float(hysteresis)
        self.log = log
        self.clock = clock
        self._alerted = set()

    def check(self, snapshot):
        if not self.enabled or not snapshot:
            return
        try:
            _, high_lim = self.prefs_fn()['disk_space']
        except Exception:
            return
        for disk in snapshot:
            for volume in disk.volumes:
                if not volume.total or volume.used is None:
                    continue
                pct = 100.0 * volume.used / volume.total
                if pct >= high_lim:
                    if volume.letter not in self._alerted:
                        self._alerted.add(volume.letter)
                        msg = (f'Volume {volume.letter}: está com {round(pct)}% usado '
                               f'({fmt_size(volume.free)} livre). Considere liberar espaço.')
                        self.log(f'disks: critical space: {msg}')
                        self.notifier('Disco quase cheio', msg)
                elif pct < high_lim - self.hysteresis:
                    self._alerted.discard(volume.letter)


def _ascii_at(buf, offset):
    if not offset or offset >= len(buf):
        return ''
    end = buf.find(b'\0', offset)
    return bytes(buf[offset:end if end >= 0 else len(buf)]).decode('ascii', 'replace').strip()


def parse_device_descriptor(buf):
    """Model ('vendor product') from a STORAGE_DEVICE_DESCRIPTOR, or None."""
    if len(buf) < 20:
        return None
    vendor_at, product_at = struct.unpack_from('<II', buf, 12)
    text = ' '.join(part for part in (_ascii_at(buf, vendor_at), _ascii_at(buf, product_at)) if part)
    return text or None


def parse_disk_extents(buf):
    """DiskNumber of the first extent of a VOLUME_DISK_EXTENTS, or None."""
    if len(buf) < 12 or struct.unpack_from('<I', buf, 0)[0] < 1:
        return None
    return struct.unpack_from('<I', buf, 8)[0]


# -- Win32 collection ---------------------------------------------------------
PDH_FMT_DOUBLE = 0x00000200
PDH_FMT_NOCAP100 = 0x00008000
PDH_MORE_DATA = 0x800007D2
PDH_PATHS = {'idle': r'\PhysicalDisk(*)\% Idle Time',
             'read': r'\PhysicalDisk(*)\Disk Read Bytes/sec',
             'write': r'\PhysicalDisk(*)\Disk Write Bytes/sec'}


class PdhReader:
    """English counter paths (PdhAddEnglishCounterW) so a Portuguese Windows works too. No admin."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self._ctypes = ctypes

        class Value(ctypes.Structure):
            _fields_ = [('CStatus', wintypes.DWORD), ('doubleValue', ctypes.c_double)]

        class Item(ctypes.Structure):
            _fields_ = [('szName', wintypes.LPWSTR), ('FmtValue', Value)]

        self._Item = Item
        pdh = ctypes.WinDLL('pdh')  # Private instance: argtypes stay local.
        handle = wintypes.HANDLE
        pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(handle)]
        pdh.PdhAddEnglishCounterW.argtypes = [handle, wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(handle)]
        pdh.PdhCollectQueryData.argtypes = [handle]
        pdh.PdhGetFormattedCounterArrayW.argtypes = [handle, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                                     ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        pdh.PdhCloseQuery.argtypes = [handle]
        for name in ('PdhOpenQueryW', 'PdhAddEnglishCounterW', 'PdhCollectQueryData',
                     'PdhGetFormattedCounterArrayW', 'PdhCloseQuery'):
            getattr(pdh, name).restype = wintypes.DWORD
        self._pdh = pdh
        self._query = handle()
        self._check(pdh.PdhOpenQueryW(None, 0, ctypes.byref(self._query)), 'PdhOpenQueryW')
        self._counters = {}
        try:
            for key, path in PDH_PATHS.items():
                counter = handle()
                self._check(pdh.PdhAddEnglishCounterW(self._query, path, 0, ctypes.byref(counter)), path)
                self._counters[key] = counter
            self._check(pdh.PdhCollectQueryData(self._query), 'PdhCollectQueryData')  # Rates need two.
        except OSError:
            self.close()
            raise

    @staticmethod
    def _check(status, what):
        if status != 0:
            raise OSError(f'pdh: {what} failed: {status & 0xFFFFFFFF:#x}')

    def _array(self, counter):
        ctypes = self._ctypes
        from ctypes import wintypes
        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        fmt = PDH_FMT_DOUBLE | PDH_FMT_NOCAP100
        status = self._pdh.PdhGetFormattedCounterArrayW(counter, fmt, ctypes.byref(size), ctypes.byref(count), None)
        if status != PDH_MORE_DATA:
            self._check(status, 'PdhGetFormattedCounterArrayW(size)')
            return {}
        buffer = ctypes.create_string_buffer(size.value)
        self._check(self._pdh.PdhGetFormattedCounterArrayW(counter, fmt, ctypes.byref(size), ctypes.byref(count),
                                                           buffer), 'PdhGetFormattedCounterArrayW')
        items = ctypes.cast(buffer, ctypes.POINTER(self._Item))
        result = {}
        for i in range(count.value):
            item = items[i]
            valid = item.FmtValue.CStatus in (0, 1)  # PDH_CSTATUS_VALID_DATA / NEW_DATA
            result[item.szName] = float(item.FmtValue.doubleValue) if valid else None
        return result

    def read(self, letters=None):  # `letters` is accepted for the PsutilCounters interface.
        self._check(self._pdh.PdhCollectQueryData(self._query), 'PdhCollectQueryData')
        arrays = {key: self._array(counter) for key, counter in self._counters.items()}
        names = set().union(*(set(values) for values in arrays.values()))
        return {name: {key: arrays[key].get(name) for key in PDH_PATHS} for name in names}

    def close(self):
        if self._query:
            self._pdh.PdhCloseQuery(self._query)
            self._query = self._ctypes.c_void_p(None)


def _kernel32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL('kernel32', use_last_error=True)  # Private instance.
    k.GetLogicalDrives.restype = wintypes.DWORD
    k.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    k.GetDriveTypeW.restype = wintypes.UINT
    k.GetDiskFreeSpaceExW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_ulonglong),
                                      ctypes.POINTER(ctypes.c_ulonglong), ctypes.POINTER(ctypes.c_ulonglong)]
    k.GetDiskFreeSpaceExW.restype = wintypes.BOOL
    k.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                                        ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
    k.GetVolumeInformationW.restype = wintypes.BOOL
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k.CreateFileW.restype = wintypes.HANDLE
    k.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    k.DeviceIoControl.restype = wintypes.BOOL
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    return k


DRIVE_FIXED = 3


def fixed_volumes():
    import ctypes
    k = _kernel32()
    mask = k.GetLogicalDrives()
    result = {}
    for bit in range(26):
        if not mask & (1 << bit):
            continue
        letter = chr(ord('A') + bit)
        root = f'{letter}:\\'
        if k.GetDriveTypeW(root) != DRIVE_FIXED:
            continue
        caller, total, free = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong()
        if k.GetDiskFreeSpaceExW(root, ctypes.byref(caller), ctypes.byref(total), ctypes.byref(free)):
            sizes = (total.value, total.value - free.value, free.value)
        else:
            sizes = (None, None, None)
        name = ctypes.create_unicode_buffer(261)
        label = name.value if k.GetVolumeInformationW(root, name, 261, None, None, None, None, 0) else ''
        result[letter] = Volume(letter, label, *sizes)
    return result


_OPEN_EXISTING, _SHARE_RW = 3, 0x1 | 0x2
_INVALID_HANDLE = -1
IOCTL_STORAGE_QUERY_PROPERTY = 0x2D1400
IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x560000


def _device_ioctl(path, code, inbuf=b''):
    """Open with access 0 (no admin needed for these FILE_ANY_ACCESS ioctls) and return the output."""
    import ctypes
    from ctypes import wintypes
    k = _kernel32()
    handle = k.CreateFileW(path, 0, _SHARE_RW, None, _OPEN_EXISTING, 0, None)
    if handle is None or handle == ctypes.c_void_p(_INVALID_HANDLE).value:
        return None
    try:
        out = ctypes.create_string_buffer(1024)
        returned = wintypes.DWORD(0)
        source = ctypes.create_string_buffer(inbuf, len(inbuf)) if inbuf else None
        if not k.DeviceIoControl(handle, code, source, len(inbuf), out, len(out), ctypes.byref(returned), None):
            return None
        return out.raw[:returned.value]
    finally:
        k.CloseHandle(handle)


def read_model(index):
    query = struct.pack('<II4x', 0, 0)  # StorageDeviceProperty, PropertyStandardQuery
    data = _device_ioctl(rf'\\.\PhysicalDrive{index}', IOCTL_STORAGE_QUERY_PROPERTY, query)
    return None if data is None else parse_device_descriptor(data)


def volume_disk_number(letter):
    data = _device_ioctl(rf'\\.\{letter}:', IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS)
    return None if data is None else parse_disk_extents(data)


class PsutilCounters:
    """Fallback without PDH: rates from psutil deltas, activity unknown (None)."""

    def __init__(self, volume_disk=volume_disk_number, io=None, clock=None):
        self.volume_disk = volume_disk
        self.io = io
        self.clock = clock or time.monotonic
        self._disk_of = {}
        self._previous, self._previous_at = None, None

    def read(self, letters):
        if self.io is None:
            import psutil
            self.io = lambda: psutil.disk_io_counters(perdisk=True)
        groups = {}
        for letter in sorted(letters):
            if letter not in self._disk_of:
                self._disk_of[letter] = self.volume_disk(letter)
            index = self._disk_of[letter]
            if index is not None:
                groups.setdefault(index, []).append(letter)
        now, sample = self.clock(), self.io() or {}
        elapsed = None if self._previous_at is None else now - self._previous_at
        result = {}
        for index, own in groups.items():
            rates = {'read': None, 'write': None}
            current, before = sample.get(f'PhysicalDrive{index}'), (self._previous or {}).get(f'PhysicalDrive{index}')
            if current is not None and before is not None and elapsed and elapsed > 0:
                for key in ('read', 'write'):
                    delta = getattr(current, key + '_bytes') - getattr(before, key + '_bytes')
                    rates[key] = delta / elapsed if delta >= 0 else 0.0
            result[f'{index} ' + ' '.join(f'{letter}:' for letter in own)] = dict(idle=None, **rates)
        self._previous, self._previous_at = sample, now
        return result


class DiskSource:
    """Counters every read; space every `space_every` reads; models when the disk set changes."""

    def __init__(self, counters=None, fallback=None, volumes=fixed_volumes, model=read_model, space_every=5,
                 log=lambda message: None, temps=None, temp_fail_limit=6):
        self._counters = counters
        self._fallback = fallback
        self._volumes_fn, self._model_fn = volumes, model
        self._temps_fn = temps if temps is not None else (read_lhm_disk_temps if counters is None else (lambda: None))
        self.space_every = space_every
        self.temp_fail_limit = max(1, int(temp_fail_limit))
        self.log = log
        self._volumes, self._reads = {}, 0
        self._models, self._instances = {}, None
        self._temps = None
        self._temp_failures = 0
        self._temp_failing = False

    def _counter_values(self):
        if self._counters is None:
            try:
                self._counters = PdhReader()
            except OSError as exc:
                self.log(f'disks: pdh unavailable, using psutil: {exc}')
                self._counters = self._fallback or PsutilCounters()
        try:
            return self._counters.read(tuple(self._volumes))
        except OSError as exc:
            if self._counters is self._fallback:
                raise
            self.log(f'disks: pdh failed, using psutil: {exc}')
            self._counters = self._fallback = self._fallback or PsutilCounters()
            return self._counters.read(tuple(self._volumes))

    @staticmethod
    def _has_temps(data):
        if not isinstance(data, dict) or not data:
            return False
        if 'by_model' in data or 'by_index' in data:
            return bool(data.get('by_model') or data.get('by_index'))
        return True

    def _refresh_temps(self):
        fresh = self._temps_fn()
        if self._has_temps(fresh):
            self._temps = fresh
            self._temp_failures = 0
            if self._temp_failing:
                self._temp_failing = False
                self.log('disks: lhm temps recovered')
            return
        self._temp_failures += 1
        if not self._temp_failing and self._temps is not None:
            self._temp_failing = True
            self.log('disks: lhm temps unavailable; keeping last reading briefly')
        if self._temp_failures >= self.temp_fail_limit:
            self._temps = None

    def read(self):
        if self._reads % self.space_every == 0:
            self._volumes = self._volumes_fn()
            self._refresh_temps()
        self._reads += 1
        counters = self._counter_values()
        instances = frozenset(counters)
        if instances != self._instances:
            self._instances = instances
            self._models = {}
            for name in sorted(counters):
                parsed = parse_instance(name)
                if parsed is not None:
                    self._models[parsed[0]] = self._model_fn(parsed[0])
        return build_snapshot(counters, self._volumes, self._models, self._temps)


class DiskMonitor(threading.Thread):
    """One per process: collects every interval_s and keeps the last snapshot for the Tk thread."""

    def __init__(self, source=None, interval_s=1.0, log=lambda message: None, on_snapshot=None):
        super().__init__(daemon=True, name='DiskMonitor')
        self.source = source
        self.interval_s = interval_s
        self.log = log
        self.on_snapshot = on_snapshot
        self._lock = threading.Lock()
        self._snapshot = None
        self._stop_evt = threading.Event()  # Not "_stop": that would shadow Thread's own.
        self._failing = False

    def snapshot(self):
        with self._lock:
            return self._snapshot

    def stop(self):
        self._stop_evt.set()

    def cycle(self):
        try:
            if self.source is None:
                self.source = DiskSource(log=self.log)
            result = self.source.read()
        except Exception as exc:  # Never let a disk reading take anything down.
            if not self._failing:
                self._failing = True
                self.log(f'disks: collection failed: {exc}')
            return
        if self._failing:
            self._failing = False
            self.log('disks: collection recovered')
        with self._lock:
            self._snapshot = result
        if self.on_snapshot is not None:
            try:
                self.on_snapshot(result)
            except Exception as exc:
                self.log(f'disks: on_snapshot failed: {exc}')

    def run(self):
        while not self._stop_evt.is_set():
            self.cycle()
            self._stop_evt.wait(self.interval_s)
