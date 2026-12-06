"""Text and icon sizing preferences: pure clamping, scaling and atomic [window] persistence."""
from ping_config import save_window_settings

DEFAULT_FONT_SIZE = 8
MIN_FONT_SIZE = 6
MAX_FONT_SIZE = 14

DEFAULT_ICON_SIZE = 8
MIN_ICON_SIZE = 6
MAX_ICON_SIZE = 18

DEFAULT_DETAILS_SCALE = 100
MIN_DETAILS_SCALE = 80
MAX_DETAILS_SCALE = 160
DETAILS_SCALE_STEP = 10


def _clamp_int(value, minimum, maximum, fallback):
    try:
        number = int(round(float(str(value).strip())))
    except (TypeError, ValueError):
        return fallback
    return max(minimum, min(maximum, number))


def clamp_font_size(value):
    return _clamp_int(value, MIN_FONT_SIZE, MAX_FONT_SIZE, DEFAULT_FONT_SIZE)


def clamp_icon_size(value, fallback=DEFAULT_ICON_SIZE):
    return _clamp_int(value, MIN_ICON_SIZE, MAX_ICON_SIZE, fallback)


def clamp_details_scale(value):
    return _clamp_int(value, MIN_DETAILS_SCALE, MAX_DETAILS_SCALE, DEFAULT_DETAILS_SCALE)


def load_text_sizes(cfg):
    """Read widget font_size, icon_size and details_scale from a ConfigParser or [window] mapping."""
    if hasattr(cfg, 'has_section'):
        section = cfg['window'] if cfg.has_section('window') else {}
    else:
        section = cfg or {}
    font_size = clamp_font_size(section.get('font_size', DEFAULT_FONT_SIZE))
    raw_icon = section.get('icon_size')
    if raw_icon is None or str(raw_icon).strip() == '':
        icon_size = clamp_icon_size(font_size, fallback=font_size)
    else:
        icon_size = clamp_icon_size(raw_icon, fallback=font_size)
    details_scale = clamp_details_scale(section.get('details_scale', DEFAULT_DETAILS_SCALE))
    return {
        'font_size': font_size,
        'icon_size': icon_size,
        'details_scale': details_scale,
    }


def apply_text_sizes_to_cfg(cfg, values):
    """Update [window] in-memory (used for live preview and cancel rollback)."""
    normalized = {
        'font_size': clamp_font_size(values.get('font_size', DEFAULT_FONT_SIZE)),
        'icon_size': clamp_icon_size(values.get('icon_size', DEFAULT_ICON_SIZE)),
        'details_scale': clamp_details_scale(values.get('details_scale', DEFAULT_DETAILS_SCALE)),
    }
    if hasattr(cfg, 'has_section'):
        if not cfg.has_section('window'):
            cfg.add_section('window')
        target = cfg['window']
    else:
        target = cfg
    target['font_size'] = str(normalized['font_size'])
    target['icon_size'] = str(normalized['icon_size'])
    target['details_scale'] = str(normalized['details_scale'])
    return normalized


def save_text_sizes(path, cfg, values):
    """Validate, persist atomically into [window] and update in-memory cfg."""
    normalized = apply_text_sizes_to_cfg(cfg, values)
    save_window_settings(
        path,
        font_size=str(normalized['font_size']),
        icon_size=str(normalized['icon_size']),
        details_scale=str(normalized['details_scale']),
    )
    return normalized


def scaled_pt(base_pt, scale, minimum=6):
    return max(minimum, int(round(base_pt * clamp_details_scale(scale) / 100.0)))


def scaled_px(base_px, scale, minimum=1):
    return max(minimum, int(round(base_px * clamp_details_scale(scale) / 100.0)))


def shrunk_icon_size(base_font, base_icon, shrunk_font, min_size=MIN_ICON_SIZE):
    """Proportional icon size when taskbar space forces the text to shrink."""
    base_font = max(1, int(base_font))
    base_icon = max(min_size, int(base_icon))
    shrunk_font = max(1, int(shrunk_font))
    scaled = int(round(base_icon * (shrunk_font / base_font)))
    return max(min_size, min(base_icon, scaled))
