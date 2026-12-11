"""Pure-Python country flag icon renderer for Tkinter (PhotoImage) and HTML export.

Windows does not render Unicode regional-indicator flag emojis in Segoe UI Emoji
(it displays plain two-letter text instead). This module draws crisp, recognizable
pixel flags using Python stdlib only (no Pillow, no external assets, no network),
with a subtle border so light flags stay clear on dark backgrounds.
"""
import base64
import hashlib
import struct
import zlib

DEFAULT_WIDTH = 18
DEFAULT_HEIGHT = 12
BORDER_RGB = (62, 69, 82)


def _hex(h):
    h = h.lstrip('#')
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


# Common palette
RED = _hex('#d52b1e')
CRIMSON = _hex('#b22234')
DARK_RED = _hex('#9e1b32')
MAROON = _hex('#8a1538')
ORANGE = _hex('#ff8c00')
SAFFRON = _hex('#ff9933')
GOLD = _hex('#ffd700')
YELLOW = _hex('#f7d117')
GREEN = _hex('#009c3b')
DARK_GREEN = _hex('#006847')
FOREST = _hex('#007a3d')
LIGHT_BLUE = _hex('#75aadb')
SKY = _hex('#00a3e0')
BLUE = _hex('#0052b4')
NAVY = _hex('#002868')
DARK_BLUE = _hex('#012169')
WHITE = _hex('#f4f6f8')
BLACK = _hex('#14171c')
PURPLE = _hex('#7a4ca0')
TEAL = _hex('#207898')
SLATE = _hex('#4e5866')
AMBER = _hex('#c47d1e')


# Compact declarative specs for common flag layouts:
#   ('h', (c1, c2, ...))                equal horizontal bands
#   ('hw', ((c1, w1), (c2, w2), ...))   weighted horizontal bands
#   ('v', (c1, c2, ...))                equal vertical bands
#   ('vw', ((c1, w1), (c2, w2), ...))   weighted vertical bands
#   ('nordic', (bg, fimb_or_None, cross))
#   ('disc', (bg, disc_rgb, cx_ratio))
#   ('tri_left', (h_colors_tuple, tri_rgb))
SIMPLE_FLAGS = {
    # Horizontal bicolors / tricolors / weighted stripes
    'DE': ('h', (BLACK, RED, GOLD)),
    'NL': ('h', (_hex('#ae1c28'), WHITE, _hex('#21468b'))),
    'LU': ('h', (RED, WHITE, SKY)),
    'AT': ('h', (RED, WHITE, RED)),
    'RU': ('h', (WHITE, BLUE, RED)),
    'UA': ('h', (_hex('#0057b7'), _hex('#ffd700'))),
    'PL': ('h', (WHITE, _hex('#dc143c'))),
    'ID': ('h', (RED, WHITE)),
    'MC': ('h', (CRIMSON, WHITE)),
    'HU': ('h', (_hex('#ce2939'), WHITE, _hex('#477050'))),
    'BG': ('h', (WHITE, _hex('#00966e'), _hex('#d62612'))),
    'EE': ('h', (_hex('#0072ce'), BLACK, WHITE)),
    'LT': ('h', (_hex('#fdb913'), _hex('#006a44'), _hex('#c1272d'))),
    'LV': ('hw', ((DARK_RED, 2), (WHITE, 1), (DARK_RED, 2))),
    'CO': ('hw', ((YELLOW, 2), (BLUE, 1), (RED, 1))),
    'EC': ('hw', ((YELLOW, 2), (BLUE, 1), (CRIMSON, 1))),
    'VE': ('h', (YELLOW, BLUE, RED)),
    'BO': ('h', (RED, YELLOW, FOREST)),
    'PY': ('h', (RED, WHITE, BLUE)),
    'ES': ('hw', ((RED, 1), (YELLOW, 2), (RED, 1))),
    'CR': ('hw', ((NAVY, 1), (WHITE, 1), (RED, 2), (WHITE, 1), (NAVY, 1))),
    'TH': ('hw', ((RED, 1), (WHITE, 1), (NAVY, 2), (WHITE, 1), (RED, 1))),
    'EG': ('h', (RED, WHITE, BLACK)),
    'IQ': ('h', (RED, WHITE, BLACK)),
    'YE': ('h', (RED, WHITE, BLACK)),
    'SY': ('h', (RED, WHITE, BLACK)),
    'IR': ('h', (FOREST, WHITE, RED)),
    'HR': ('h', (RED, WHITE, BLUE)),
    'RS': ('h', (RED, BLUE, WHITE)),
    'SI': ('h', (WHITE, BLUE, RED)),
    'SK': ('h', (WHITE, BLUE, RED)),
    'AM': ('h', (RED, BLUE, ORANGE)),
    'AZ': ('h', (SKY, RED, GREEN)),
    'GH': ('h', (RED, GOLD, FOREST)),
    'ET': ('h', (FOREST, GOLD, RED)),
    'KE': ('hw', ((BLACK, 2), (WHITE, 1), (CRIMSON, 2), (WHITE, 1), (FOREST, 2))),
    'HN': ('h', (SKY, WHITE, SKY)),
    'SV': ('h', (BLUE, WHITE, BLUE)),
    'NI': ('h', (BLUE, WHITE, BLUE)),
    'UZ': ('h', (SKY, WHITE, GREEN)),
    'LA': ('hw', ((RED, 1), (NAVY, 2), (RED, 1))),
    'KH': ('hw', ((BLUE, 1), (RED, 2), (BLUE, 1))),
    'MM': ('h', (YELLOW, GREEN, RED)),
    'BY': ('hw', ((RED, 2), (GREEN, 1))),
    'MA': ('h', (CRIMSON,)),
    'AL': ('h', (RED,)),
    'KG': ('h', (RED,)),
    'ME': ('h', (CRIMSON,)),

    # Vertical bicolors / tricolors
    'FR': ('v', (NAVY, WHITE, RED)),
    'IT': ('v', (GREEN, WHITE, RED)),
    'IE': ('v', (GREEN, WHITE, ORANGE)),
    'BE': ('v', (BLACK, YELLOW, RED)),
    'RO': ('v', (NAVY, YELLOW, RED)),
    'MD': ('v', (BLUE, YELLOW, RED)),
    'PE': ('v', (RED, WHITE, RED)),
    'GT': ('v', (LIGHT_BLUE, WHITE, LIGHT_BLUE)),
    'NG': ('v', (DARK_GREEN, WHITE, DARK_GREEN)),
    'CI': ('v', (ORANGE, WHITE, GREEN)),
    'SN': ('v', (GREEN, YELLOW, RED)),
    'CM': ('v', (GREEN, RED, YELLOW)),
    'ML': ('v', (GREEN, YELLOW, RED)),
    'MT': ('v', (WHITE, RED)),
    'PT': ('vw', ((DARK_GREEN, 2), (RED, 3))),
    'DZ': ('v', (DARK_GREEN, WHITE)),
    'PK': ('vw', ((WHITE, 1), (DARK_GREEN, 3))),
    'QA': ('vw', ((WHITE, 1), (MAROON, 3))),
    'BH': ('vw', ((WHITE, 1), (RED, 3))),
    'MN': ('v', (RED, BLUE, RED)),

    # Nordic crosses
    'SE': ('nordic', (_hex('#006aa7'), None, _hex('#fecc00'))),
    'DK': ('nordic', (_hex('#c8102e'), None, WHITE)),
    'FI': ('nordic', (WHITE, None, _hex('#003580'))),
    'NO': ('nordic', (_hex('#ba0c2f'), WHITE, _hex('#00205b'))),
    'IS': ('nordic', (_hex('#02529c'), WHITE, _hex('#dc1e35'))),

    # Disc flags
    'JP': ('disc', (WHITE, _hex('#bc002d'), 0.50)),
    'BD': ('disc', (DARK_GREEN, _hex('#f42a41'), 0.45)),
    'PW': ('disc', (SKY, YELLOW, 0.45)),
    'KZ': ('disc', (SKY, GOLD, 0.50)),
    'TN': ('disc', (RED, WHITE, 0.50)),

    # Left triangle + horizontal bands
    'CZ': ('tri_left', ((WHITE, RED), NAVY)),
    'PH': ('tri_left', ((BLUE, RED), WHITE)),
    'JO': ('tri_left', ((BLACK, WHITE, FOREST), RED)),
    'PS': ('tri_left', ((BLACK, WHITE, FOREST), RED)),
    'SD': ('tri_left', ((RED, WHITE, BLACK), FOREST)),
    'KW': ('tri_left', ((FOREST, WHITE, RED), BLACK)),
    'BS': ('tri_left', ((SKY, YELLOW, SKY), BLACK)),
}


class _Canvas:
    """Tiny pure-Python 24-bit RGB canvas for drawing crisp mini flags."""

    def __init__(self, width, height, fill=BLACK):
        self.w = int(width)
        self.h = int(height)
        self.buf = bytearray(self.w * self.h * 3)
        self.fill_rect(0, 0, self.w, self.h, fill)

    def set_px(self, x, y, rgb):
        if 0 <= x < self.w and 0 <= y < self.h:
            i = (y * self.w + x) * 3
            self.buf[i] = rgb[0]
            self.buf[i + 1] = rgb[1]
            self.buf[i + 2] = rgb[2]

    def fill_rect(self, x0, y0, x1, y1, rgb):
        x0 = max(0, int(x0))
        y0 = max(0, int(y0))
        x1 = min(self.w, int(x1))
        y1 = min(self.h, int(y1))
        r, g, b = rgb
        for y in range(y0, y1):
            base = y * self.w * 3
            for x in range(x0, x1):
                i = base + x * 3
                self.buf[i] = r
                self.buf[i + 1] = g
                self.buf[i + 2] = b

    def fill_circle(self, cx, cy, radius, rgb):
        r2 = radius * radius
        for y in range(self.h):
            dy = (y + 0.5) - cy
            for x in range(self.w):
                dx = (x + 0.5) - cx
                if dx * dx + dy * dy <= r2:
                    self.set_px(x, y, rgb)

    def fill_diamond(self, cx, cy, rx, ry, rgb):
        for y in range(self.h):
            dy = abs((y + 0.5) - cy) / max(0.5, ry)
            for x in range(self.w):
                dx = abs((x + 0.5) - cx) / max(0.5, rx)
                if dx + dy <= 1.0:
                    self.set_px(x, y, rgb)

    def fill_left_triangle(self, apex_x, rgb):
        cy = self.h / 2.0
        for y in range(self.h):
            dist_y = abs((y + 0.5) - cy) / max(0.5, cy)
            max_x = int(round(apex_x * (1.0 - dist_y)))
            if max_x > 0:
                self.fill_rect(0, y, max_x, y + 1, rgb)

    def add_border(self, rgb=BORDER_RGB):
        for x in range(self.w):
            self.set_px(x, 0, rgb)
            self.set_px(x, self.h - 1, rgb)
        for y in range(self.h):
            self.set_px(0, y, rgb)
            self.set_px(self.w - 1, y, rgb)


def _draw_horizontal_weighted(c, pairs):
    total = sum(w for _, w in pairs)
    acc = 0
    for idx, (rgb, weight) in enumerate(pairs):
        y0 = int(round(c.h * acc / total))
        acc += weight
        y1 = c.h if idx == len(pairs) - 1 else int(round(c.h * acc / total))
        c.fill_rect(0, y0, c.w, y1, rgb)


def _draw_vertical_weighted(c, pairs):
    total = sum(w for _, w in pairs)
    acc = 0
    for idx, (rgb, weight) in enumerate(pairs):
        x0 = int(round(c.w * acc / total))
        acc += weight
        x1 = c.w if idx == len(pairs) - 1 else int(round(c.w * acc / total))
        c.fill_rect(x0, 0, x1, c.h, rgb)


def _draw_union_jack(c, x0=0, y0=0, w=None, h=None):
    w = c.w if w is None else w
    h = c.h if h is None else h
    c.fill_rect(x0, y0, x0 + w, y0 + h, DARK_BLUE)
    # Diagonals
    for yy in range(h):
        for xx in range(w):
            nx = (xx + 0.5) / max(1, w)
            ny = (yy + 0.5) / max(1, h)
            d1 = abs(nx - ny)
            d2 = abs(nx - (1.0 - ny))
            d = min(d1, d2)
            if d < 0.065:
                c.set_px(x0 + xx, y0 + yy, RED)
            elif d < 0.13:
                c.set_px(x0 + xx, y0 + yy, WHITE)
    # Center white + red cross
    cx = x0 + w // 2
    cy = y0 + h // 2
    cw = max(1, w // 6)
    ch = max(1, h // 5)
    c.fill_rect(x0, cy - ch, x0 + w, cy + ch + 1, WHITE)
    c.fill_rect(cx - cw, y0, cx + cw + 1, y0 + h, WHITE)
    rcw = max(0, cw - 1)
    rch = max(0, ch - 1)
    c.fill_rect(x0, cy - rch, x0 + w, cy + rch + 1, RED)
    c.fill_rect(cx - rcw, y0, cx + rcw + 1, y0 + h, RED)


def _draw_special_flag(code, c):
    w, h = c.w, c.h
    if code == 'BR':
        c.fill_rect(0, 0, w, h, GREEN)
        c.fill_diamond(w / 2.0, h / 2.0, w * 0.40, h * 0.39, YELLOW)
        r = min(w, h) * 0.25
        c.fill_circle(w / 2.0, h / 2.0, r, BLUE)
        # Subtle white equatorial band across the blue globe
        by = h // 2
        for x in range(int(w / 2.0 - r + 1), int(w / 2.0 + r)):
            c.set_px(x, by, WHITE)
        return True

    if code == 'US':
        for y in range(h):
            c.fill_rect(0, y, w, y + 1, CRIMSON if y % 2 == 0 else WHITE)
        cw = max(5, int(round(w * 0.44)))
        ch = max(4, int(round(h * 0.55)))
        c.fill_rect(0, 0, cw, ch, NAVY)
        for sy in range(1, ch - 1, 2):
            for sx in range(1, cw - 1, 2):
                c.set_px(sx, sy, WHITE)
        return True

    if code == 'CA':
        side = max(3, w // 4)
        c.fill_rect(0, 0, side, h, RED)
        c.fill_rect(side, 0, w - side, h, WHITE)
        c.fill_rect(w - side, 0, w, h, RED)
        cx, cy = w // 2, h // 2
        c.fill_diamond(cx, cy, max(2.2, w * 0.14), max(2.2, h * 0.28), RED)
        c.set_px(cx, min(h - 2, cy + max(2, h // 4)), RED)
        return True

    if code in ('GB', 'UK'):
        _draw_union_jack(c)
        return True

    if code == 'CH':
        c.fill_rect(0, 0, w, h, RED)
        cx, cy = w // 2, h // 2
        arm_x = max(2, w // 5)
        arm_y = max(2, h // 3)
        thick = max(1, min(w, h) // 10)
        c.fill_rect(cx - arm_x, cy - thick, cx + arm_x + 1, cy + thick + 1, WHITE)
        c.fill_rect(cx - thick, cy - arm_y, cx + thick + 1, cy + arm_y + 1, WHITE)
        return True

    if code == 'KR':
        c.fill_rect(0, 0, w, h, WHITE)
        r = min(w, h) * 0.27
        cx, cy = w / 2.0, h / 2.0
        for y in range(h):
            dy = (y + 0.5) - cy
            for x in range(w):
                dx = (x + 0.5) - cx
                if dx * dx + dy * dy <= r * r:
                    c.set_px(x, y, RED if dy < 0 else BLUE)
        # Corner trigram hints
        for ox, oy in ((2, 2), (w - 4, 2), (2, h - 4), (w - 4, h - 4)):
            c.fill_rect(ox, oy, ox + 2, oy + 2, BLACK)
        return True

    if code == 'CN':
        c.fill_rect(0, 0, w, h, RED)
        c.fill_rect(2, 2, 5, 5, YELLOW)
        for sx, sy in ((6, 1), (7, 3), (7, 5), (6, 6)):
            c.set_px(sx, sy, YELLOW)
        return True

    if code == 'TW':
        c.fill_rect(0, 0, w, h, RED)
        cw, ch = w // 2, h // 2
        c.fill_rect(0, 0, cw, ch, NAVY)
        c.fill_circle(cw / 2.0, ch / 2.0, max(1.3, min(cw, ch) * 0.3), WHITE)
        return True

    if code == 'HK':
        c.fill_rect(0, 0, w, h, RED)
        cx, cy = w // 2, h // 2
        for dx, dy in ((0, -2), (2, 0), (-2, 0), (1, 2), (-1, 2)):
            c.set_px(cx + dx, cy + dy, WHITE)
        return True

    if code == 'AR':
        _draw_horizontal_weighted(c, ((LIGHT_BLUE, 1), (WHITE, 1), (LIGHT_BLUE, 1)))
        c.fill_circle(w / 2.0, h / 2.0, max(1.3, h * 0.14), GOLD)
        return True

    if code == 'MX':
        _draw_vertical_weighted(c, ((DARK_GREEN, 1), (WHITE, 1), (RED, 1)))
        c.fill_circle(w / 2.0, h / 2.0, max(1.3, h * 0.14), _hex('#7a5230'))
        return True

    if code == 'IN':
        _draw_horizontal_weighted(c, ((SAFFRON, 1), (WHITE, 1), (FOREST, 1)))
        c.fill_circle(w / 2.0, h / 2.0, max(1.3, h * 0.14), NAVY)
        return True

    if code == 'CL':
        _draw_horizontal_weighted(c, ((WHITE, 1), (RED, 1)))
        cw = max(5, w // 3)
        ch = h // 2
        c.fill_rect(0, 0, cw, ch, BLUE)
        c.set_px(cw // 2, ch // 2, WHITE)
        return True

    if code == 'UY':
        for y in range(h):
            c.fill_rect(0, y, w, y + 1, WHITE if y % 2 == 0 else BLUE)
        cw, ch = max(5, w // 3), max(4, h // 2)
        c.fill_rect(0, 0, cw, ch, WHITE)
        c.fill_circle(cw / 2.0, ch / 2.0, max(1.2, min(cw, ch) * 0.3), GOLD)
        return True

    if code == 'GR':
        for y in range(h):
            c.fill_rect(0, y, w, y + 1, BLUE if y % 2 == 0 else WHITE)
        cw, ch = max(5, int(round(w * 0.38))), max(5, int(round(h * 0.55)))
        c.fill_rect(0, 0, cw, ch, BLUE)
        c.fill_rect(0, ch // 2, cw, ch // 2 + 1, WHITE)
        c.fill_rect(cw // 2, 0, cw // 2 + 1, ch, WHITE)
        return True

    if code == 'IL':
        c.fill_rect(0, 0, w, h, WHITE)
        c.fill_rect(0, 2, w, 3, BLUE)
        c.fill_rect(0, h - 3, w, h - 2, BLUE)
        c.fill_diamond(w / 2.0, h / 2.0, max(1.8, w * 0.11), max(1.8, h * 0.18), BLUE)
        return True

    if code == 'TR':
        c.fill_rect(0, 0, w, h, RED)
        c.fill_circle(w * 0.38, h / 2.0, h * 0.25, WHITE)
        c.fill_circle(w * 0.44, h / 2.0, h * 0.20, RED)
        c.set_px(int(w * 0.62), h // 2, WHITE)
        return True

    if code in ('AU', 'NZ'):
        c.fill_rect(0, 0, w, h, DARK_BLUE)
        _draw_union_jack(c, 0, 0, max(6, w // 2), max(5, h // 2))
        star_rgb = WHITE if code == 'AU' else RED
        for sx, sy in ((int(w * 0.72), int(h * 0.25)), (int(w * 0.82), int(h * 0.50)),
                       (int(w * 0.66), int(h * 0.55)), (int(w * 0.75), int(h * 0.78))):
            c.set_px(sx, sy, star_rgb)
        if code == 'AU':
            c.fill_rect(w // 4 - 1, int(h * 0.68), w // 4 + 1, int(h * 0.68) + 2, WHITE)
        return True

    if code == 'SG':
        _draw_horizontal_weighted(c, ((RED, 1), (WHITE, 1)))
        c.fill_circle(w * 0.24, h * 0.26, max(1.6, h * 0.16), WHITE)
        c.fill_circle(w * 0.30, h * 0.26, max(1.3, h * 0.13), RED)
        return True

    if code == 'MY':
        for y in range(h):
            c.fill_rect(0, y, w, y + 1, RED if y % 2 == 0 else WHITE)
        cw, ch = max(6, int(w * 0.45)), max(5, int(h * 0.55))
        c.fill_rect(0, 0, cw, ch, NAVY)
        c.fill_circle(cw * 0.45, ch * 0.5, max(1.4, ch * 0.3), GOLD)
        return True

    if code == 'VN':
        c.fill_rect(0, 0, w, h, RED)
        c.fill_diamond(w / 2.0, h / 2.0, max(2.2, w * 0.16), max(2.2, h * 0.26), YELLOW)
        return True

    if code == 'ZA':
        _draw_horizontal_weighted(c, ((RED, 1), (WHITE, 1), (BLUE, 1)))
        cy = h // 2
        c.fill_rect(0, cy - 1, w, cy + 2, FOREST)
        c.fill_left_triangle(int(w * 0.45), FOREST)
        c.fill_left_triangle(int(w * 0.28), BLACK)
        return True

    if code == 'EU':
        c.fill_rect(0, 0, w, h, BLUE)
        cx, cy = w / 2.0, h / 2.0
        for dx, dy in ((0, -3), (2, -2), (3, 0), (2, 2), (0, 3), (-2, 2), (-3, 0), (-2, -2)):
            c.set_px(int(round(cx + dx)), int(round(cy + dy)), GOLD)
        return True

    if code == 'AE':
        _draw_horizontal_weighted(c, ((FOREST, 1), (WHITE, 1), (BLACK, 1)))
        c.fill_rect(0, 0, max(3, w // 4), h, RED)
        return True

    if code == 'SA':
        c.fill_rect(0, 0, w, h, DARK_GREEN)
        c.fill_rect(3, h // 2 - 1, w - 3, h // 2 + 1, WHITE)
        return True

    if code == 'CU':
        for y in range(h):
            c.fill_rect(0, y, w, y + 1, BLUE if y % 2 == 0 else WHITE)
        c.fill_left_triangle(int(w * 0.45), RED)
        c.set_px(max(2, int(w * 0.15)), h // 2, WHITE)
        return True

    if code == 'PR':
        for y in range(h):
            c.fill_rect(0, y, w, y + 1, RED if y % 2 == 0 else WHITE)
        c.fill_left_triangle(int(w * 0.45), BLUE)
        c.set_px(max(2, int(w * 0.15)), h // 2, WHITE)
        return True

    if code == 'PA':
        hw, hh = w // 2, h // 2
        c.fill_rect(0, 0, hw, hh, WHITE)
        c.fill_rect(hw, 0, w, hh, RED)
        c.fill_rect(0, hh, hw, h, BLUE)
        c.fill_rect(hw, hh, w, h, WHITE)
        c.set_px(hw // 2, hh // 2, BLUE)
        c.set_px(hw + hw // 2, hh + hh // 2, RED)
        return True

    if code == 'DO':
        hw, hh = w // 2, h // 2
        c.fill_rect(0, 0, hw, hh, NAVY)
        c.fill_rect(hw, 0, w, hh, RED)
        c.fill_rect(0, hh, hw, h, RED)
        c.fill_rect(hw, hh, w, h, NAVY)
        c.fill_rect(hw - 1, 0, hw + 1, h, WHITE)
        c.fill_rect(0, hh - 1, w, hh + 1, WHITE)
        return True

    if code == 'JM':
        c.fill_rect(0, 0, w, h, FOREST)
        for y in range(h):
            for x in range(w):
                nx = (x + 0.5) / max(1, w)
                ny = (y + 0.5) / max(1, h)
                d = min(abs(nx - ny), abs(nx - (1.0 - ny)))
                if d < 0.11:
                    c.set_px(x, y, GOLD)
                elif (nx < ny and nx < 1.0 - ny) or (nx > ny and nx > 1.0 - ny):
                    c.set_px(x, y, BLACK)
        return True

    if code == 'GE':
        c.fill_rect(0, 0, w, h, WHITE)
        c.fill_rect(0, h // 2 - 1, w, h // 2 + 1, RED)
        c.fill_rect(w // 2 - 1, 0, w // 2 + 1, h, RED)
        for sx, sy in ((w // 4, h // 4), (3 * w // 4, h // 4), (w // 4, 3 * h // 4), (3 * w // 4, 3 * h // 4)):
            c.set_px(sx, sy, RED)
        return True

    # Non-public / special scope badges
    if code == 'LAN':
        c.fill_rect(0, 0, w, h, _hex('#183c54'))
        # Stylized mini LAN nodes + bus line
        cy = h // 2
        c.fill_rect(3, cy, w - 3, cy + 1, _hex('#6bc5ff'))
        for nx in (4, w // 2, w - 5):
            c.fill_rect(nx - 1, cy - 3, nx + 2, cy - 1, _hex('#6bc5ff'))
            c.set_px(nx, cy - 1, _hex('#6bc5ff'))
            c.fill_rect(nx - 1, cy + 2, nx + 2, cy + 4, WHITE)
        return True

    if code == 'LO':
        c.fill_rect(0, 0, w, h, _hex('#2e333c'))
        c.fill_rect(4, 3, w - 4, h - 3, _hex('#788394'))
        c.fill_rect(6, 5, w - 6, h - 5, _hex('#2e333c'))
        return True

    if code == 'NAT':
        c.fill_rect(0, 0, w, h, _hex('#4a3418'))
        c.fill_rect(3, h // 2 - 1, w - 3, h // 2 + 1, _hex('#ffb347'))
        c.fill_rect(w // 2 - 1, 3, w // 2 + 1, h - 3, _hex('#ffb347'))
        return True

    if code == 'MC':
        c.fill_rect(0, 0, w, h, _hex('#35214a'))
        c.fill_circle(w / 2.0, h / 2.0, min(w, h) * 0.25, _hex('#c792ea'))
        return True

    if code in ('UNKNOWN', '', '--'):
        c.fill_rect(0, 0, w, h, _hex('#202733'))
        r = min(w, h) * 0.36
        c.fill_circle(w / 2.0, h / 2.0, r, _hex('#3b5678'))
        cx, cy = w // 2, h // 2
        c.fill_rect(max(2, int(cx - r)), cy, min(w - 2, int(cx + r + 1)), cy + 1, _hex('#8db7e8'))
        c.fill_rect(cx, max(2, int(cy - r)), cx + 1, min(h - 2, int(cy + r + 1)), _hex('#8db7e8'))
        return True

    return False


def _draw_simple_spec(spec, c):
    kind, val = spec
    if kind == 'h':
        _draw_horizontal_weighted(c, [(col, 1) for col in val])
    elif kind == 'hw':
        _draw_horizontal_weighted(c, val)
    elif kind == 'v':
        _draw_vertical_weighted(c, [(col, 1) for col in val])
    elif kind == 'vw':
        _draw_vertical_weighted(c, val)
    elif kind == 'nordic':
        bg, fimb, cross = val
        c.fill_rect(0, 0, c.w, c.h, bg)
        cx = max(3, int(round(c.w * 0.34)))
        cy = c.h // 2
        if fimb is not None:
            c.fill_rect(0, cy - 2, c.w, cy + 3, fimb)
            c.fill_rect(cx - 2, 0, cx + 3, c.h, fimb)
        c.fill_rect(0, cy - 1, c.w, cy + 2, cross)
        c.fill_rect(cx - 1, 0, cx + 2, c.h, cross)
    elif kind == 'disc':
        bg, disc_rgb, cx_ratio = val
        c.fill_rect(0, 0, c.w, c.h, bg)
        c.fill_circle(c.w * cx_ratio, c.h / 2.0, min(c.w, c.h) * 0.29, disc_rgb)
    elif kind == 'tri_left':
        h_colors, tri_rgb = val
        _draw_horizontal_weighted(c, [(col, 1) for col in h_colors])
        c.fill_left_triangle(int(c.w * 0.48), tri_rgb)


def _draw_fallback_country(code, c):
    """Deterministic pleasing two-band + emblem badge for less common ISO-2 codes."""
    digest = hashlib.sha256(code.encode('ascii', errors='ignore')).digest()
    palette = (
        _hex('#2b6cb0'), _hex('#2f855a'), _hex('#c53030'), _hex('#b7791f'),
        _hex('#6b46c1'), _hex('#2c7a7b'), _hex('#c05621'), _hex('#2b4c7e'),
    )
    c1 = palette[digest[0] % len(palette)]
    c2 = palette[(digest[1] + 3) % len(palette)]
    if c2 == c1:
        c2 = WHITE
    _draw_horizontal_weighted(c, ((c1, 1), (c2, 1)))
    c.fill_circle(c.w / 2.0, c.h / 2.0, max(1.3, c.h * 0.16), GOLD)


def resolve_flag_key(row_or_info):
    """Return (flag_key, short_code_text) for a report row or ip_info dict."""
    if not isinstance(row_or_info, dict):
        return 'UNKNOWN', '--'
    info = row_or_info.get('info') if isinstance(row_or_info.get('info'), dict) else row_or_info
    scope = row_or_info.get('scope') or info.get('scope') or 'public'
    if scope != 'public':
        mapping = {
            'private': ('LAN', 'LAN'),
            'link_local': ('LAN', 'LL'),
            'loopback': ('LO', 'LO'),
            'cgnat': ('NAT', 'NAT'),
            'multicast': ('MC', 'MC'),
            'reserved': ('LO', 'RES'),
        }
        return mapping.get(scope, ('LAN', 'LOC'))
    cc = (info.get('country_code') or info.get('rdap_country') or '').strip().upper()
    if len(cc) == 2 and cc.isalpha():
        return cc, cc
    return 'UNKNOWN', '--'


def render_flag_rgb(code, width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT):
    """Render flag `code` to (width, height, rgb_bytes)."""
    w = max(12, min(48, int(width)))
    h = max(8, min(32, int(height)))
    key = (code or 'UNKNOWN').strip().upper()
    canvas = _Canvas(w, h, fill=_hex('#202733'))
    if not _draw_special_flag(key, canvas):
        spec = SIMPLE_FLAGS.get(key)
        if spec is not None:
            _draw_simple_spec(spec, canvas)
        elif len(key) == 2 and key.isalpha():
            _draw_fallback_country(key, canvas)
        else:
            _draw_special_flag('UNKNOWN', canvas)
    canvas.add_border()
    return w, h, bytes(canvas.buf)


def flag_ppm_bytes(code, width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT):
    """Return binary PPM (P6) bytes accepted directly by tk.PhotoImage(data=...)."""
    w, h, rgb = render_flag_rgb(code, width=width, height=height)
    header = f'P6\n{w} {h}\n255\n'.encode('ascii')
    return header + rgb


def _png_chunk(chunk_type, data):
    body = chunk_type + data
    return struct.pack('>I', len(data)) + body + struct.pack('>I', zlib.crc32(body) & 0xFFFFFFFF)


def flag_png_bytes(code, width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT):
    """Return valid 24-bit RGB PNG bytes using stdlib zlib/struct only."""
    w, h, rgb = render_flag_rgb(code, width=width, height=height)
    stride = w * 3
    raw = bytearray()
    for y in range(h):
        raw.append(0)  # Filter type 0 (None)
        start = y * stride
        raw.extend(rgb[start:start + stride])
    ihdr = struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return (
        b'\x89PNG\r\n\x1a\n'
        + _png_chunk(b'IHDR', ihdr)
        + _png_chunk(b'IDAT', idat)
        + _png_chunk(b'IEND', b'')
    )


def flag_data_uri(code, width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT):
    """Return an inline data:image/png;base64,... URI for self-contained HTML reports."""
    b64 = base64.b64encode(flag_png_bytes(code, width=width, height=height)).decode('ascii')
    return f'data:image/png;base64,{b64}'


class FlagImageCache:
    """Tkinter PhotoImage cache keyed by (code, width, height) to prevent GC loss."""

    def __init__(self, master, width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT):
        self.master = master
        self.width = max(12, min(48, int(width)))
        self.height = max(8, min(32, int(height)))
        self._cache = {}

    def get(self, code):
        key = ((code or 'UNKNOWN').strip().upper(), self.width, self.height)
        img = self._cache.get(key)
        if img is not None:
            return img
        import tkinter as tk
        data = flag_ppm_bytes(key[0], width=self.width, height=self.height)
        img = tk.PhotoImage(master=self.master, data=data)
        self._cache[key] = img
        return img

    def clear(self):
        self._cache.clear()
