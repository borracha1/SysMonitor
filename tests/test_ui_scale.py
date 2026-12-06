"""Tests for text & icon sizing: pure helpers, atomic persistence, live preview editor,
and scaling in DiskWindow and TrafficHistoryWindow."""
import configparser
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import Mock

import disk_monitor as dm
from disk_ui import DiskWindow
import traffic_history as th
import traffic_history_ui as th_ui
import ui_scale as us
from ui_scale_ui import open_text_size_editor

GB = 1024 ** 3
PREFS = {'disk': (50, 75, 90), 'disk_space': (80, 90), 'colors': ('#5fb0ff', '#ff9d5f', '#ff6b6b')}


class PureScaleTests(unittest.TestCase):
    def test_defaults_and_legacy_icon_fallback(self):
        cfg = configparser.ConfigParser()
        self.assertEqual(us.load_text_sizes(cfg), {'font_size': 8, 'icon_size': 8, 'details_scale': 100})
        cfg['window'] = {'font_size': '11'}
        # When icon_size is absent, it follows font_size for backwards compatibility.
        self.assertEqual(us.load_text_sizes(cfg), {'font_size': 11, 'icon_size': 11, 'details_scale': 100})

    def test_clamps_out_of_range_and_garbage_values(self):
        cfg = configparser.ConfigParser()
        cfg['window'] = {'font_size': '99', 'icon_size': '2', 'details_scale': '500'}
        self.assertEqual(us.load_text_sizes(cfg), {
            'font_size': us.MAX_FONT_SIZE,
            'icon_size': us.MIN_ICON_SIZE,
            'details_scale': us.MAX_DETAILS_SCALE,
        })
        cfg['window'] = {'font_size': 'abc', 'icon_size': '', 'details_scale': 'nope'}
        self.assertEqual(us.load_text_sizes(cfg), {'font_size': 8, 'icon_size': 8, 'details_scale': 100})

    def test_save_text_sizes_persists_atomically_and_updates_cfg(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.ini'
            path.write_text('[window]\nnet_split = true\n', encoding='utf-8')
            cfg = configparser.ConfigParser()
            cfg.read(path, encoding='utf-8')
            saved = us.save_text_sizes(path, cfg, {'font_size': 10, 'icon_size': 13, 'details_scale': 120})
            self.assertEqual(saved, {'font_size': 10, 'icon_size': 13, 'details_scale': 120})
            self.assertEqual(cfg['window']['font_size'], '10')
            self.assertEqual(cfg['window']['icon_size'], '13')
            self.assertEqual(cfg['window']['details_scale'], '120')
            # Existing keys stay untouched on disk.
            reloaded = configparser.ConfigParser()
            reloaded.read(path, encoding='utf-8')
            self.assertEqual(reloaded['window']['net_split'], 'true')
            self.assertEqual(us.load_text_sizes(reloaded), saved)

    def test_scaled_helpers_and_shrunk_icon_size(self):
        self.assertEqual(us.scaled_pt(10, 100), 10)
        self.assertEqual(us.scaled_pt(10, 130), 13)
        self.assertEqual(us.scaled_pt(8, 80), 6)
        self.assertEqual(us.scaled_px(140, 120), 168)
        self.assertEqual(us.shrunk_icon_size(10, 12, 8), 10)
        self.assertEqual(us.shrunk_icon_size(10, 10, 6), 6)
        self.assertEqual(us.shrunk_icon_size(8, 6, 6), 6)


class TextSizeEditorTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'config.ini'
        self.path.write_text('[window]\nfont_size = 8\nicon_size = 8\ndetails_scale = 100\n', encoding='utf-8')
        self.cfg = configparser.ConfigParser()
        self.cfg.read(self.path, encoding='utf-8')

    def tearDown(self):
        editor = getattr(self.root, '_text_size_editor', None)
        if editor is not None:
            editor.close()
        self.root.destroy()

    def test_live_preview_and_cancel_restores_original(self):
        previews = []
        saved_calls = []
        editor = open_text_size_editor(
            self.root, self.cfg, self.path,
            on_preview=previews.append,
            on_saved=saved_calls.append,
            work_area=lambda: (0, 0, 1920, 1040),
        )
        # Reopening returns the same singleton editor.
        self.assertIs(open_text_size_editor(self.root, self.cfg, self.path), editor)

        # Increase font_size while linked: icon_size follows too.
        editor.step_font(1)
        self.assertEqual(previews[-1], {'font_size': 9, 'icon_size': 9, 'details_scale': 100})
        self.assertEqual(self.cfg['window']['font_size'], '9')

        # Stepping icon independently unlinks and changes only icon_size.
        editor.step_icon(2)
        self.assertEqual(previews[-1], {'font_size': 9, 'icon_size': 11, 'details_scale': 100})

        # Increase details scale.
        editor.step_details(10)
        self.assertEqual(previews[-1], {'font_size': 9, 'icon_size': 11, 'details_scale': 110})

        # Cancel restores original cfg and calls on_preview with original values.
        editor.cancel()
        self.assertEqual(saved_calls, [])
        self.assertEqual(us.load_text_sizes(self.cfg), {'font_size': 8, 'icon_size': 8, 'details_scale': 100})
        self.assertEqual(previews[-1], {'font_size': 8, 'icon_size': 8, 'details_scale': 100})

    def test_save_persists_new_sizes(self):
        saved_calls = []
        editor = open_text_size_editor(
            self.root, self.cfg, self.path,
            on_saved=saved_calls.append,
            work_area=lambda: (0, 0, 1920, 1040),
        )
        editor.step_font(2)
        editor.step_details(20)
        editor.save()
        self.assertEqual(saved_calls, [{'font_size': 10, 'icon_size': 10, 'details_scale': 120}])
        reloaded = configparser.ConfigParser()
        reloaded.read(self.path, encoding='utf-8')
        self.assertEqual(us.load_text_sizes(reloaded), {'font_size': 10, 'icon_size': 10, 'details_scale': 120})


class ScaledDetailsWindowsTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        self.root.destroy()

    def test_disk_window_scales_fonts_and_bars_dynamically(self):
        scale = [100]

        class Mon:
            def snapshot(self):
                return (dm.Disk(0, 'SSD', 10.0, 0.0, 0.0,
                                (dm.Volume('C', 'Sys', 100 * GB, 50 * GB, 50 * GB),)),)

        win = DiskWindow(self.root, Mon(), lambda: PREFS,
                         work_area=lambda: (0, 0, 1920, 1040),
                         scale_fn=lambda: scale[0])
        try:
            win.show()
            font_100 = win.blocks[0]['title'].cget('font')
            bar_w_100 = int(win.blocks[0]['volumes'][0]['bar'].cget('width'))
            scale[0] = 140
            win.apply_scale()
            font_140 = win.blocks[0]['title'].cget('font')
            bar_w_140 = int(win.blocks[0]['volumes'][0]['bar'].cget('width'))
            self.assertNotEqual(font_100, font_140)
            self.assertGreater(bar_w_140, bar_w_100)
        finally:
            win.close()

    def test_traffic_history_window_scales_fonts_dynamically(self):
        scale = [100]
        history = Mock()
        history.clock.return_value = 1_000_000
        history.points_between.return_value = [th.FamilyPoint(1_000_000 - 10, 500, 200, 0)]
        win = th_ui.TrafficHistoryWindow(
            self.root, history, lambda v: f'{v}B', '#ff9d5f', '#5fb0ff',
            work_area=lambda: (0, 0, 1920, 1040),
            scale_fn=lambda: scale[0],
        )
        try:
            win.show('ipv4')
            f100 = win._ui_pt(9)
            scale[0] = 130
            win.apply_scale()
            f130 = win._ui_pt(9)
            self.assertGreater(f130, f100)
            self.assertIn(str(f130), str(win._buttons['ipv4'].cget('font')))
        finally:
            win.close()


if __name__ == '__main__':
    unittest.main()
