"""Regression tests: Y-axis labels like '159.4 Mbps' must never clip off the left edge."""
import tkinter as tk
import unittest
from unittest.mock import Mock

import traffic_history as th
import traffic_history_ui as ui

NOW = 1_000_000


def fmt_mbps(bps):
    mbps = (bps * 8) / 1_000_000
    if mbps < 1:
        return f'{(bps * 8) / 1_000:.0f} Kbps'
    return f'{mbps:.1f} Mbps'


class AxisMarginRegressionTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        self.root.destroy()

    def _y_label_left(self, canvas, target_text):
        for item in canvas.find_all():
            if canvas.type(item) == 'text' and canvas.itemcget(item, 'text') == target_text:
                bbox = canvas.bbox(item)
                self.assertIsNotNone(bbox)
                return bbox[0]
        self.fail(f'Y-axis label {target_text!r} not found on canvas')

    def test_bug_2026_12_06_159_4_mbps_is_not_clipped_on_left_edge(self):
        peak_bps = round(159.4 * 1_000_000 / 8)
        history = Mock()
        history.clock.return_value = NOW
        history.points_between.return_value = [th.FamilyPoint(NOW - 30, peak_bps, peak_bps, 0)]
        for scale in (100, 140):
            with self.subTest(scale=scale):
                win = ui.TrafficHistoryWindow(
                    self.root, history, fmt_mbps, '#ff9d5f', '#5fb0ff',
                    work_area=lambda: (0, 0, 1920, 1040),
                    scale_fn=lambda s=scale: s,
                )
                try:
                    win.show('ipv6')
                    win.window.update_idletasks()
                    win.window.update()
                    left = self._y_label_left(win.canvas, '159.4 Mbps')
                    self.assertGreaterEqual(left, 4, f'159.4 Mbps clipped on left edge (x={left}) at scale={scale}')
                finally:
                    win.close()

    def test_latency_large_ms_label_is_not_clipped_at_high_scale(self):
        history = Mock()
        history.clock.return_value = NOW
        history.points_between.return_value = [th.FamilyPoint(NOW - 30, 0, 0, 0, 1250, 20)]
        win = ui.LatencyHistoryWindow(
            self.root, history, fmt_mbps, '#ff9d5f', '#5fb0ff',
            work_area=lambda: (0, 0, 1920, 1040),
            ping_targets=lambda: {'ipv4': ('8.8.8.8', '1.1.1.1')},
            scale_fn=lambda: 150,
        )
        try:
            win.show('ipv4')
            win.window.update_idletasks()
            win.window.update()
            left = self._y_label_left(win.canvas, '1250 ms')
            self.assertGreaterEqual(left, 4, f'1250 ms clipped on left edge (x={left})')
        finally:
            win.close()


if __name__ == '__main__':
    unittest.main()
