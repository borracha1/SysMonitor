"""Regression tests: detail windows (Traffic, Latency, Disks) open in front and do not minimize on taskbar click."""
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

import disk_monitor as dm
import disk_ui
import traffic_history_ui as ui
import test_ping_group_views as views
from net_split import is_click, net_family_at


class BringToFrontTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        self.root.destroy()

    def test_brings_new_window_in_front_and_does_not_leave_topmost_stuck(self):
        win = tk.Toplevel(self.root)
        win.geometry('200x120+40+40')
        seen_topmost = []
        original_attributes = win.attributes

        def spy_attributes(*args):
            if args == ('-topmost', True) or args == ('-topmost', False):
                seen_topmost.append(args[1])
            return original_attributes(*args)

        win.attributes = spy_attributes
        try:
            ui.bring_window_to_front(win)
            self.assertEqual(seen_topmost, [True, False])
            self.assertFalse(bool(original_attributes('-topmost')))
            self.assertEqual(win.state(), 'normal')
        finally:
            win.destroy()

    def test_restores_minimized_window_to_normal(self):
        win = tk.Toplevel(self.root)
        win.geometry('200x120+40+40')
        win.update()
        win.iconify()
        win.update()
        self.assertEqual(win.state(), 'iconic')
        try:
            ui.bring_window_to_front(win)
            win.update()
            self.assertEqual(win.state(), 'normal')
        finally:
            win.destroy()

    def test_preserves_maximized_window_state(self):
        win = tk.Toplevel(self.root)
        win.geometry('200x120+40+40')
        win.update()
        win.state('zoomed')
        win.update()
        self.assertEqual(win.state(), 'zoomed')
        try:
            ui.bring_window_to_front(win)
            win.update()
            self.assertEqual(win.state(), 'zoomed')
        finally:
            win.destroy()


class FirstOpenBringsToFrontTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        self.root.destroy()

    def test_disk_window_first_show_brings_window_to_front(self):
        monitor = Mock(snapshot=Mock(return_value=()))
        prefs = {'disk': (50, 75, 90), 'disk_space': (80, 90), 'colors': ('#5fb0ff', '#ff9d5f', '#ff6b6b')}
        dw = disk_ui.DiskWindow(self.root, monitor, lambda: prefs, work_area=lambda: (0, 0, 1920, 1040))
        try:
            with patch.object(disk_ui, 'bring_window_to_front', wraps=ui.bring_window_to_front) as spy:
                dw.show()
                spy.assert_called_once_with(dw.window)
        finally:
            dw.close()

    def test_traffic_and_latency_first_show_bring_window_to_front(self):
        history = Mock(clock=Mock(return_value=1_000_000), points_between=Mock(return_value=[]))
        for cls in (ui.TrafficHistoryWindow, ui.LatencyHistoryWindow):
            with self.subTest(cls=cls.__name__):
                hw = cls(self.root, history, lambda v: f'{v}B', '#111', '#222',
                         work_area=lambda: (0, 0, 1920, 1040))
                try:
                    with patch.object(ui, 'bring_window_to_front', wraps=ui.bring_window_to_front) as spy:
                        hw.show('ipv4')
                        spy.assert_called_once_with(hw.window)
                finally:
                    hw.close()


class TaskbarClickReleaseTests(unittest.TestCase):
    def make_window(self):
        helper = views.GroupViewTests()
        ns = helper.namespace()
        window = helper.window(ns)
        ns.update(TRAFFIC_HISTORY_UI=Mock(), LATENCY_HISTORY_UI=Mock(),
                  net_family_at=net_family_at, is_click=is_click)
        window.mode = 'taskbar'
        window.click_catcher = Mock()
        window._hover = Mock()
        window._on_net_click = Mock()
        return window

    def test_taskbar_opens_on_button_release_after_press_not_button_press(self):
        window = self.make_window()
        window._bind_traffic_click()
        root_binds = {call.args[0]: call.args[1] for call in window.root.bind.call_args_list}
        catcher_binds = {call.args[0]: call.args[1] for call in window.click_catcher.bind.call_args_list}
        self.assertIn('<ButtonPress-1>', root_binds)
        self.assertIn('<ButtonRelease-1>', root_binds)
        self.assertIn('<ButtonPress-1>', catcher_binds)
        self.assertIn('<ButtonRelease-1>', catcher_binds)
        self.assertNotIn('<Button-1>', root_binds)
        # Release without press (e.g. drag from outside onto taskbar) must not open anything.
        root_binds['<ButtonRelease-1>'](None)
        window._on_net_click.assert_not_called()
        # Press then release triggers _on_net_click once on release, not on press.
        root_binds['<ButtonPress-1>'](None)
        window._on_net_click.assert_not_called()
        root_binds['<ButtonRelease-1>'](None)
        window._on_net_click.assert_called_once_with()
        # A second stray release without a new press does nothing.
        root_binds['<ButtonRelease-1>'](None)
        window._on_net_click.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
