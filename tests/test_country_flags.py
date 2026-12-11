"""Unit tests for country_flags.py (pure-Python flag rendering and Tk PhotoImage cache)."""
import tkinter as tk
import unittest

from country_flags import (
    FlagImageCache,
    flag_data_uri,
    flag_png_bytes,
    flag_ppm_bytes,
    render_flag_rgb,
    resolve_flag_key,
)


class CountryFlagsPureTests(unittest.TestCase):
    def test_resolve_flag_key_public_rdap_and_scopes(self):
        self.assertEqual(resolve_flag_key({'scope': 'public', 'info': {'country_code': 'br'}}), ('BR', 'BR'))
        self.assertEqual(resolve_flag_key({'scope': 'public', 'info': {'rdap_country': 'us'}}), ('US', 'US'))
        self.assertEqual(resolve_flag_key({'scope': 'public', 'info': {}}), ('UNKNOWN', '--'))
        self.assertEqual(resolve_flag_key({'scope': 'private', 'info': {}}), ('LAN', 'LAN'))
        self.assertEqual(resolve_flag_key({'scope': 'loopback', 'info': {}}), ('LO', 'LO'))
        self.assertEqual(resolve_flag_key({'scope': 'cgnat', 'info': {}}), ('NAT', 'NAT'))
        self.assertEqual(resolve_flag_key({'scope': 'link_local', 'info': {}}), ('LAN', 'LL'))
        self.assertEqual(resolve_flag_key({'scope': 'multicast', 'info': {}}), ('MC', 'MC'))

    def test_render_distinct_flags_and_formats(self):
        codes = ('BR', 'US', 'DE', 'JP', 'GB', 'FR', 'NL', 'SE', 'CA', 'AU', 'LAN', 'LO', 'NAT', 'UNKNOWN', 'MU')
        rendered = {}
        for code in codes:
            w, h, rgb = render_flag_rgb(code, width=18, height=12)
            self.assertEqual((w, h), (18, 12))
            self.assertEqual(len(rgb), 18 * 12 * 3)
            rendered[code] = rgb
        # Iconic flags must not be identical to each other or to unknown.
        self.assertNotEqual(rendered['BR'], rendered['US'])
        self.assertNotEqual(rendered['BR'], rendered['DE'])
        self.assertNotEqual(rendered['JP'], rendered['UNKNOWN'])
        self.assertNotEqual(rendered['LAN'], rendered['LO'])

        ppm = flag_ppm_bytes('BR', 18, 12)
        self.assertTrue(ppm.startswith(b'P6\n18 12\n255\n'))
        png = flag_png_bytes('BR', 18, 12)
        self.assertTrue(png.startswith(b'\x89PNG\r\n\x1a\n'))
        uri = flag_data_uri('US', 18, 12)
        self.assertTrue(uri.startswith('data:image/png;base64,'))


class CountryFlagsTkTests(unittest.TestCase):
    def test_flag_image_cache_builds_and_reuses_photoimage(self):
        root = tk.Tk()
        root.withdraw()
        try:
            cache = FlagImageCache(root, width=18, height=12)
            img1 = cache.get('BR')
            img2 = cache.get('br')
            img_us = cache.get('US')
            self.assertIs(img1, img2)
            self.assertIsNot(img1, img_us)
            self.assertEqual((img1.width(), img1.height()), (18, 12))
            cache.clear()
        finally:
            root.destroy()


if __name__ == '__main__':
    unittest.main()
