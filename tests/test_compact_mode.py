"""Configurable taskbar compact mode: pure logic, editor dialog and real-Tk widget integration."""
import ast
import configparser
from pathlib import Path
import tempfile
import threading
import tkinter as tk
import tkinter.font as tkfont
import unittest
from unittest.mock import Mock

import compact_mode as cm
import compact_mode_ui as cm_ui
import disk_monitor as dm
import net_split as net
import ping_monitor as pm
from test_ping_views import load_definitions
from test_taskbar_clicks import namespace


class PureCompactModeTests(unittest.TestCase):
    def test_defaults_match_legacy_compact_behavior(self):
        cfg = configparser.ConfigParser()
        loaded = cm.load_compact_mode(cfg)
        self.assertEqual(loaded, cm.DEFAULT_COMPACT)
        self.assertEqual(
            cm.visible_for_level(2, loaded, net_available=True, ping_enabled=True, disk_enabled=True),
            {'net': True, 'net_split': False, 'ping': True, 'hw': True, 'mem': False, 'disk': False},
        )

    def test_load_handles_invalid_entries_and_all_false_safely(self):
        cfg = configparser.ConfigParser()
        cfg['compact_mode'] = {'net': 'false', 'net_split': 'true', 'ping': 'bogus', 'hw': 'yes', 'mem': '1', 'disk': '0'}
        loaded = cm.load_compact_mode(cfg)
        self.assertEqual(loaded, {'net': False, 'net_split': False, 'ping': True, 'hw': True, 'mem': True, 'disk': False})

        cfg['compact_mode'] = {k: 'false' for k in cm.ITEMS}
        self.assertEqual(cm.load_compact_mode(cfg), cm.DEFAULT_COMPACT)

    def test_validate_rejects_empty_selection_and_clears_orphan_split(self):
        with self.assertRaises(ValueError):
            cm.validate_compact_mode({k: False for k in cm.ITEMS})
        validated = cm.validate_compact_mode({'net': False, 'net_split': True, 'ping': False,
                                              'hw': True, 'mem': False, 'disk': True})
        self.assertFalse(validated['net_split'])
        self.assertTrue(validated['hw'])
        self.assertTrue(validated['disk'])

    def test_save_persists_atomically_and_preserves_other_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.ini'
            path.write_text('[window]\nfont_size = 8\n', encoding='utf-8')
            cfg = configparser.ConfigParser()
            cfg.read(path, encoding='utf-8')
            saved = cm.save_compact_mode(path, cfg, {'net': True, 'net_split': True, 'ping': False,
                                                     'hw': True, 'mem': False, 'disk': True})
            self.assertTrue(saved['net_split'])
            self.assertFalse(saved['ping'])
            self.assertTrue(saved['disk'])
            reloaded = configparser.ConfigParser()
            reloaded.read(path, encoding='utf-8')
            self.assertEqual(reloaded['window']['font_size'], '8')
            self.assertEqual(cm.load_compact_mode(reloaded), saved)
            self.assertEqual(cm.load_compact_mode(cfg), saved)

    def test_level_1_applies_user_compact_and_level_2_collapses_split(self):
        keep_split = {'net': True, 'net_split': True, 'ping': False, 'hw': True, 'mem': False, 'disk': True}
        v1 = cm.visible_for_level(1, keep_split, net_available=True, ping_enabled=True, disk_enabled=True)
        self.assertEqual(v1, {'net': True, 'net_split': True, 'ping': False, 'hw': True, 'mem': False, 'disk': True})
        v2 = cm.visible_for_level(2, keep_split, net_available=True, ping_enabled=True, disk_enabled=True)
        self.assertEqual(v2, {'net': True, 'net_split': False, 'ping': False, 'hw': True, 'mem': False, 'disk': True})

    def test_fallback_keeps_net_if_only_disabled_column_was_selected(self):
        only_ping = {'net': False, 'net_split': False, 'ping': True, 'hw': False, 'mem': False, 'disk': False}
        v2 = cm.visible_for_level(2, only_ping, net_available=True, ping_enabled=False, disk_enabled=False)
        self.assertTrue(v2['net'])
        self.assertFalse(v2['ping'])


class CompactEditorTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'config.ini'
        self.cfg = configparser.ConfigParser()

    def tearDown(self):
        editor = getattr(self.root, '_compact_mode_editor', None)
        if editor is not None:
            editor.close()
        self.root.destroy()
        self.tmp.cleanup()

    def test_single_instance_validation_restore_and_save(self):
        saved_calls = []
        ed1 = cm_ui.open_compact_editor(self.root, self.cfg, self.path, on_saved=saved_calls.append,
                                        work_area=lambda: (0, 0, 1920, 1040))
        ed2 = cm_ui.open_compact_editor(self.root, self.cfg, self.path, on_saved=saved_calls.append)
        self.assertIs(ed1, ed2)

        # Unchecking net disables and clears net_split.
        ed1.vars['net_split'].set(True)
        ed1.vars['net'].set(False)
        ed1._sync_net_split_state()
        self.assertFalse(ed1.vars['net_split'].get())
        self.assertEqual(str(ed1.checks['net_split'].cget('state')), 'disabled')

        # Unchecking every column rejects save without writing.
        for key in cm.ITEMS:
            ed1.vars[key].set(False)
        ed1.save()
        self.assertTrue(ed1.error.cget('text'))
        self.assertEqual(saved_calls, [])
        self.assertFalse(self.path.exists())
        self.assertTrue(ed1.window.winfo_exists())

        # Restore defaults changes UI only; does not save yet.
        ed1.restore_defaults()
        self.assertEqual({k: ed1.vars[k].get() for k in cm.ITEMS}, cm.DEFAULT_COMPACT)
        self.assertEqual(saved_calls, [])

        # Customize and save.
        ed1.vars['net_split'].set(True)
        ed1.vars['ping'].set(False)
        ed1.vars['disk'].set(True)
        ed1.save()
        self.assertEqual(len(saved_calls), 1)
        self.assertTrue(saved_calls[0]['net_split'])
        self.assertFalse(saved_calls[0]['ping'])
        self.assertTrue(saved_calls[0]['disk'])
        self.assertIsNone(getattr(self.root, '_compact_mode_editor', None))
        reloaded = configparser.ConfigParser()
        reloaded.read(self.path, encoding='utf-8')
        self.assertEqual(cm.load_compact_mode(reloaded), saved_calls[0])


class CompactWidgetIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.ns = namespace()
        load_definitions('sys_monitor.py', {'Metrics', 'fmt_temp', 'fmt_speed', 'disk_icon_choice'}, self.ns)
        self.disk_monitor = Mock(snapshot=Mock(return_value=()))
        self.ns.update(
            threading=threading, tkfont=tkfont, APP_NAME='Compact widget test',
            ping_settings=pm.ping_settings, initial_ping_family=pm.initial_ping_family,
            ping_column_width=pm.ping_column_width, ping_marker=pm.ping_marker,
            fmt_ping_line=pm.fmt_ping_line, ping_has_problem=pm.ping_has_problem,
            PING_LOSS_COLOR='red', net_column_width=net.net_column_width,
            DISK_ICON_FALLBACK=('Segoe UI Symbol', '\U0001F5B4'),
            DISK_MONITOR=self.disk_monitor, DISK_UI=Mock(),
            alert_disk=dm.alert_disk,
        )
        tree = ast.parse(Path('sys_monitor.py').read_text(encoding='utf-8'))
        defaults = ast.literal_eval(next(n.value for n in tree.body if isinstance(n, ast.Assign)
                                        and any(isinstance(t, ast.Name) and t.id == 'DEFAULTS' for t in n.targets)))
        self.master = tk.Tk()
        self.master.overrideredirect(True)
        self.master.geometry('1800x80+20+20')
        self.master.update()
        parent = self.ns['_u32'].GetParent(self.master.winfo_id())
        self.ns['find_taskbar'] = lambda: (parent, None)
        self.cfg = configparser.ConfigParser()
        self.cfg.read_dict(defaults)
        self.cfg['window']['net_split'] = 'true'
        self.metrics = self.ns['Metrics']()
        self.metrics.net_rates = ((100, 200), (300, 400))
        self.space = Mock()
        self.space.snapshot.return_value = None
        self.window = self.ns['MonitorWindow'](self.master, self.cfg, self.metrics, 'taskbar',
                                               space_monitor=self.space)
        self.window.root.after_cancel(self.window._after_id)
        self.window._after_id = None
        self.window._update_labels()
        self.master.update()

    def tearDown(self):
        self.window._destroy()
        self.master.destroy()

    def test_custom_compact_keeps_split_and_disk_and_hides_ping_and_mem(self):
        w = self.window
        self.cfg['compact_mode'] = {'net': 'true', 'net_split': 'true', 'ping': 'false',
                                    'hw': 'true', 'mem': 'false', 'disk': 'true'}
        w._apply_space_level(1)
        self.master.update()
        self.assertTrue(w._net_active)
        self.assertEqual(len(w._net_cells), 8)
        self.assertEqual(w.lbl_up.winfo_manager(), 'place')
        self.assertEqual(w.ping_marker_label.winfo_manager(), '')
        self.assertTrue(all(lbl.winfo_manager() == '' for lbl in w.ping_labels))
        self.assertEqual(w.lbl_cpu.winfo_manager(), 'place')
        self.assertEqual(w.lbl_mem.winfo_manager(), '')
        self.assertEqual(w.lbl_disk_icon.winfo_manager(), 'place')
        # hw follows net directly with 5 px gap (no wasted ping width).
        self.assertEqual(w._cols['hw'][0], w._cols['net'][0] + w._cols['net'][1] + 5)
        self.assertEqual(w._cols['disk'][0], w._cols['hw'][0] + w._cols['hw'][1] + 5)

    def test_hiding_hw_in_compact_stays_hidden_across_label_updates(self):
        w = self.window
        self.cfg['compact_mode'] = {'net': 'true', 'net_split': 'false', 'ping': 'false',
                                    'hw': 'false', 'mem': 'true', 'disk': 'false'}
        w._apply_space_level(2)
        self.master.update()
        w._update_labels()
        self.master.update()
        for lbl in (w.lbl_cpu, w.lbl_gpu, w.lbl_cpu_temp, w.lbl_gpu_temp):
            self.assertEqual(lbl.winfo_manager(), '')
        self.assertEqual(w.lbl_mem.winfo_manager(), 'place')

    def test_saving_new_compact_config_updates_already_compact_widget_in_place(self):
        w = self.window
        w._apply_space_level(2)
        self.master.update()
        self.assertEqual(w.lbl_disk_icon.winfo_manager(), '')
        self.cfg['compact_mode'] = {'net': 'true', 'net_split': 'false', 'ping': 'false',
                                    'hw': 'true', 'mem': 'false', 'disk': 'true'}
        w._on_compact_mode_saved()
        self.master.update()
        self.assertEqual(w.lbl_disk_icon.winfo_manager(), 'place')
        self.assertEqual(w.ping_marker_label.winfo_manager(), '')

    def test_taskbar_menu_has_compact_mode_entry(self):
        self.assertIsNotNone(self.window._menu.index('Modo compacto…'))

    def test_bug_2026_12_02_compact_removes_mem_and_disk_immediately_and_keeps_v4_v6_when_it_fits(self):
        """Regression: when full layout does not fit, level 1 applies user's compact selection
        immediately (hiding MEM/Disk) and keeps v4/v6 split visible instead of eating v4/v6."""
        from taskbar_space import SpaceSnapshot
        w = self.window
        w0, w1, w2 = w._taskbar_widths()
        self.assertGreater(w0, w1)
        self.assertGreater(w1, w2)
        tr = self.ns['_win_rect'](w.embedder.tray)
        bounds = (tr.left, tr.top, tr.right, tr.bottom)
        # Space fits level 1 (no MEM/Disk, with v4/v6 split) but not full level 0.
        avail = w1 + 8
        self.assertLess(avail, w0)
        self.space.snapshot.return_value = SpaceSnapshot(
            w.embedder.tray, bounds, (tr.left + 10, tr.left + 10 + avail), (tr.right - 200, tr.right))
        w._maintain_position()
        self.master.update()
        self.assertEqual(w._space_level, 1)
        self.assertTrue(w._net_active)
        self.assertEqual(len(w._net_cells), 8)
        self.assertEqual(w.lbl_mem.winfo_manager(), '')
        self.assertEqual(w.lbl_disk_icon.winfo_manager(), '')

        # Only when space drops below w1 does level 2 collapse v4/v6 to totals (still hiding MEM/Disk).
        self.space.snapshot.return_value = SpaceSnapshot(
            w.embedder.tray, bounds, (tr.left + 10, tr.left + 10 + w2 + 4), (tr.right - 200, tr.right))
        w._maintain_position()
        self.master.update()
        self.assertEqual(w._space_level, 2)
        self.assertFalse(w._net_active)
        self.assertEqual(w.lbl_mem.winfo_manager(), '')
        self.assertEqual(w.lbl_disk_icon.winfo_manager(), '')

    def test_bug_2026_12_02_unchecking_mem_and_disk_with_split_off_never_keeps_mem_or_disk_at_level_1(self):
        w = self.window
        self.cfg['compact_mode'] = {'net': 'true', 'net_split': 'false', 'ping': 'true',
                                    'hw': 'true', 'mem': 'false', 'disk': 'false'}
        w._apply_space_level(1)
        self.master.update()
        self.assertEqual(w.lbl_mem.winfo_manager(), '')
        self.assertEqual(w.lbl_disk_icon.winfo_manager(), '')
        self.assertFalse(w._net_active)


if __name__ == '__main__':
    unittest.main()
