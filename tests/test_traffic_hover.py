"""Hover inspection on traffic and latency charts: pure geometry, formatting and Tk UI."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import traffic_history as th
import traffic_history_ui as ui
from traffic_history import FamilyPoint as P

NOW = 1_000_000
HOUR = 3600
FOUR = 4 * 3600


def event(x=400, y=100, delta=0):
    return SimpleNamespace(x=x, y=y, delta=delta)


class HoverGeometryTests(unittest.TestCase):
    def test_build_chart_exposes_samples_with_scaled_coordinates_for_traffic(self):
        points = [P(NOW - 20, 0, 50, 0), P(NOW - 10, 100, 25, 0)]
        chart = th.build_chart(points, 800, 360, NOW, 60, fmt_time=str, kind='traffic')
        _, y0, _, y1 = chart.plot
        self.assertEqual(len(chart.samples), 2)
        first, second = chart.samples
        self.assertEqual((first.first, first.last, first.count), (NOW - 20, NOW - 20, 1))
        self.assertEqual((first.down, first.up), (0, 50))
        self.assertEqual(first.y_down, y1)
        self.assertEqual(first.y_up, (y0 + y1) / 2)
        self.assertEqual((second.down, second.up), (100, 25))
        self.assertEqual(second.y_down, y0)
        self.assertIsNone(first.y_ping)

    def test_aggregated_pixel_keeps_time_range_count_and_peak(self):
        points = [P(NOW - FOUR + i * 5, 100, 50, 0) for i in range(2880)]
        points[1000] = P(points[1000].epoch, 9000, 300, 0)
        chart = th.build_chart(points, 400, 360, NOW, FOUR, fmt_time=str, kind='traffic')
        peak_sample = max(chart.samples, key=lambda s: s.down)
        self.assertEqual(peak_sample.down, 9000)
        self.assertGreater(peak_sample.count, 1)
        self.assertLess(peak_sample.first, peak_sample.last)

    def test_traffic_skips_points_with_missing_speeds_and_latency_keeps_loss_points(self):
        points = [P(NOW - 20, 100, 50, 0, 10, 20), P(NOW - 15, None, None, 2, None, None)]
        traffic = th.build_chart(points, 800, 360, NOW, 60, fmt_time=str, kind='traffic')
        self.assertEqual(len(traffic.samples), 1)
        latency = th.build_chart(points, 800, 360, NOW, 60, fmt_time=str, kind='latency')
        self.assertEqual(len(latency.samples), 2)
        self.assertEqual(latency.samples[1].mark, 2)
        self.assertIsNone(latency.samples[1].y_ping)

    def test_latency_without_ping_and_without_loss_has_no_samples_unless_loss_only_filter(self):
        points = [P(NOW - 20, 100, 50, 0), P(NOW - 10, 100, 50, 0)]
        all_latency = th.build_chart(points, 800, 360, NOW, 60, th.KIND_SERIES['latency'], fmt_time=str, kind='latency')
        self.assertEqual(all_latency.samples, ())
        loss_only = th.build_chart(points, 800, 360, NOW, 60, {'loss'}, fmt_time=str, kind='latency')
        self.assertEqual(len(loss_only.samples), 2)

    def test_hover_sample_returns_none_outside_plot_or_when_empty(self):
        chart = th.build_chart([P(NOW - 10, 100, 50, 0)], 800, 360, NOW, 60, fmt_time=str, kind='traffic')
        x0, y0, x1, y1 = chart.plot
        self.assertIsNone(th.hover_sample(None, 400, 100))
        self.assertIsNone(th.hover_sample(chart, x0 - 1, (y0 + y1) // 2))
        self.assertIsNone(th.hover_sample(chart, x1 + 1, (y0 + y1) // 2))
        self.assertIsNone(th.hover_sample(chart, (x0 + x1) // 2, y0 - 1))
        self.assertIsNone(th.hover_sample(chart, (x0 + x1) // 2, y1 + 1))
        empty = th.build_chart([], 800, 360, NOW, 60, fmt_time=str, kind='traffic')
        self.assertIsNone(th.hover_sample(empty, (x0 + x1) // 2, (y0 + y1) // 2))

    def test_hover_sample_picks_nearest_point_and_ignores_large_gaps(self):
        points = [P(NOW - 3000, 10, 5, 0), P(NOW - 100, 80, 40, 0), P(NOW - 95, 90, 45, 0)]
        chart = th.build_chart(points, 800, 360, NOW, HOUR, fmt_time=str, kind='traffic')
        _, y0, _, y1 = chart.plot
        mid_y = (y0 + y1) // 2
        s0, s1, s2 = chart.samples
        self.assertEqual(th.hover_sample(chart, s0.x + 2, mid_y), s0)
        self.assertEqual(th.hover_sample(chart, s2.x, mid_y), s2)
        # Middle of the ~50 min hole must not snap to a distant point.
        self.assertIsNone(th.hover_sample(chart, (s0.x + s1.x) // 2, mid_y))

    def test_hover_sample_bridges_consecutive_buckets_at_max_zoom_but_not_real_hole(self):
        points = [P(NOW - 55, 10, 5, 0), P(NOW - 50, 20, 10, 0), P(NOW - 10, 30, 15, 0)]
        chart = th.build_chart(points, 800, 360, NOW, 60, fmt_time=str, kind='traffic')
        _, y0, _, y1 = chart.plot
        mid_y = (y0 + y1) // 2
        s0, s1, s2 = chart.samples
        # Midpoint between two adjacent 5 s buckets (~59 px apart) still snaps cleanly.
        self.assertIn(th.hover_sample(chart, (s0.x + s1.x) / 2, mid_y), (s0, s1))
        # Midpoint of a 40 s gap does not snap.
        self.assertIsNone(th.hover_sample(chart, (s1.x + s2.x) / 2, mid_y))


class HoverFormattingTests(unittest.TestCase):
    def test_format_traffic_single_and_aggregated_and_filtered(self):
        single = th.ChartSample(100, 1000, 1000, 1, 500, 120, 0, None, None, None, 10, 20, None, None, None)
        header, rows = th.format_hover_details(single, 'traffic', {'down', 'up'}, lambda v: f'{v}B', fmt_time=str)
        self.assertEqual(header, '1000')
        self.assertEqual(rows, [('down', '↓ Download: 500B'), ('up', '↑ Upload: 120B')])

        only_down_header, only_down_rows = th.format_hover_details(single, 'traffic', {'down'}, lambda v: f'{v}B', fmt_time=str)
        self.assertEqual(only_down_header, '1000')
        self.assertEqual(only_down_rows, [('down', '↓ Download: 500B')])

        agg = th.ChartSample(100, 1000, 1020, 5, 800, None, 0, None, None, None, 10, None, None, None, None)
        header, rows = th.format_hover_details(agg, 'traffic', {'down', 'up'}, lambda v: f'{v}B', fmt_time=str)
        self.assertEqual(header, '1000 – 1020 (pico)')
        self.assertEqual(rows, [('down', '↓ Download: 800B'), ('up', '↑ Upload: --')])

    def test_format_latency_with_ips_loss_and_legacy_worst(self):
        labels = {'ping': '8.8.8.8', 'ping2': '1.1.1.1', 'pingw': 'pior dos dois'}
        ok = th.ChartSample(100, 1000, 1000, 1, None, None, 0, 12, 18, None, None, None, 50, 40, None)
        header, rows = th.format_hover_details(ok, 'latency', th.KIND_SERIES['latency'], str,
                                               ping_labels=labels, fmt_time=str)
        self.assertEqual(header, '1000')
        self.assertEqual(rows, [('ping', '8.8.8.8: 12 ms'), ('ping2', '1.1.1.1: 18 ms')])

        partial = th.ChartSample(100, 1000, 1000, 1, None, None, 1, 15, None, None, None, None, 50, None, None)
        _, rows = th.format_hover_details(partial, 'latency', th.KIND_SERIES['latency'], str,
                                          ping_labels=labels, fmt_time=str)
        self.assertEqual(rows, [('ping', '8.8.8.8: 15 ms'), ('ping2', '1.1.1.1: --'),
                                ('loss1', 'Perda: um IP sem resposta')])

        total = th.ChartSample(100, 1000, 1000, 1, None, None, 2, None, None, None, None, None, None, None, None)
        _, rows = th.format_hover_details(total, 'latency', th.KIND_SERIES['latency'], str,
                                          ping_labels=labels, fmt_time=str)
        self.assertEqual(rows, [('ping', '8.8.8.8: --'), ('ping2', '1.1.1.1: --'),
                                ('loss2', 'Perda: todos sem resposta')])

        legacy = th.ChartSample(100, 1000, 1000, 1, None, None, 0, None, None, 42, None, None, None, None, 30)
        _, rows = th.format_hover_details(legacy, 'latency', th.KIND_SERIES['latency'], str,
                                          ping_labels={'ping': '', 'ping2': '', 'pingw': 'pior dos dois'}, fmt_time=str)
        self.assertEqual(rows, [('pingw', 'pior dos dois: 42 ms')])

        _, loss_only_rows = th.format_hover_details(ok, 'latency', {'loss'}, str, ping_labels=labels, fmt_time=str)
        self.assertEqual(loss_only_rows, [('loss0', 'Perda: sem falha')])

    def test_hover_time_formatter_uses_date_only_across_midnight(self):
        same_day = th.hover_time_formatter(1_700_050_000, 1_700_053_600)
        self.assertIs(same_day, th.local_hhmmss)
        cross_day = th.hover_time_formatter(1_700_000_000, 1_700_086_400)
        self.assertIs(cross_day, th.local_date_hhmmss)

    def test_place_tooltip_box_flips_left_near_right_edge_and_clamps_inside_plot(self):
        plot = (76, 30, 784, 330)
        # Plenty of room on the right.
        left, top = th.place_tooltip_box(200, 150, 140, 60, plot)
        self.assertEqual(left, 212)
        self.assertEqual(top, 120)
        # Near right edge: flips to the left of anchor.
        left, _ = th.place_tooltip_box(750, 150, 140, 60, plot)
        self.assertEqual(left, 750 - 12 - 140)
        # Near top and bottom edges: clamped vertically.
        _, top_high = th.place_tooltip_box(200, 32, 140, 60, plot)
        self.assertEqual(top_high, 34)
        _, top_low = th.place_tooltip_box(200, 328, 140, 60, plot)
        self.assertEqual(top_low, 330 - 4 - 60)


class HoverWindowUITests(unittest.TestCase):
    def make_window(self, cls, points, targets=None):
        patcher = patch.object(ui, 'tk')
        tk_mock = patcher.start()
        self.addCleanup(patcher.stop)
        tk_mock.TclError = RuntimeError
        tk_mock.Button.side_effect = lambda *args, **kwargs: Mock()
        tk_mock.Label.side_effect = lambda *args, **kwargs: Mock()
        tk_mock.Frame.side_effect = lambda *args, **kwargs: Mock()
        master = Mock()
        history = Mock()
        history.clock.return_value = NOW
        history.points_between.return_value = points
        top = tk_mock.Toplevel.return_value
        top.winfo_exists.return_value = True
        canvas = tk_mock.Canvas.return_value
        canvas.winfo_width.return_value = 800
        canvas.winfo_height.return_value = 360
        canvas.bbox.return_value = (0, 0, 150, 50)
        window = cls(master, history, lambda v: f'{v}B', '#111', '#222',
                     work_area=lambda: (0, 0, 1920, 1040),
                     ping_targets=(lambda: targets) if targets else None)
        window.show('ipv4')
        return window, canvas, history

    def test_binds_motion_and_leave_and_draws_traffic_hover(self):
        points = [P(NOW - 100, 500, 200, 0)]
        window, canvas, _ = self.make_window(ui.TrafficHistoryWindow, points)
        bound = {call.args[0] for call in canvas.bind.call_args_list}
        self.assertIn('<Motion>', bound)
        self.assertIn('<Leave>', bound)

        sample = window._chart.samples[0]
        canvas.create_line.reset_mock()
        canvas.create_oval.reset_mock()
        canvas.create_rectangle.reset_mock()
        canvas.create_text.reset_mock()

        window._on_motion(event(x=sample.x, y=150))

        # Crosshair vertical line, 2 dots (down + up), background box and texts.
        self.assertTrue(any('hover' in call.kwargs.get('tags', ()) for call in canvas.create_line.call_args_list))
        curve_dots = [call.kwargs.get('fill') for call in canvas.create_oval.call_args_list
                      if 'hover_box' not in call.kwargs.get('tags', ())]
        self.assertEqual(set(curve_dots), {'#111', '#222'})
        self.assertTrue(any('hover' in call.kwargs.get('tags', ()) for call in canvas.create_rectangle.call_args_list))
        texts = [call.kwargs.get('text', '') for call in canvas.create_text.call_args_list]
        self.assertTrue(any('↓ Download: 500B' in t for t in texts))
        self.assertTrue(any('↑ Upload: 200B' in t for t in texts))

    def test_draws_latency_hover_with_ip_labels_and_loss(self):
        points = [P(NOW - 100, 500, 200, 1, 14, None)]
        window, canvas, _ = self.make_window(ui.LatencyHistoryWindow, points,
                                             targets={'ipv4': ('8.8.8.8', '1.1.1.1')})
        sample = window._chart.samples[0]
        canvas.create_oval.reset_mock()
        canvas.create_text.reset_mock()

        window._on_motion(event(x=sample.x, y=150))

        curve_dots = [call.kwargs.get('fill') for call in canvas.create_oval.call_args_list
                      if 'hover_box' not in call.kwargs.get('tags', ())]
        self.assertEqual(curve_dots, [ui.PING_COLOR])
        texts = [call.kwargs.get('text', '') for call in canvas.create_text.call_args_list]
        self.assertTrue(any('8.8.8.8: 14 ms' in t for t in texts))
        self.assertTrue(any('1.1.1.1: --' in t for t in texts))
        self.assertTrue(any('Perda: um IP sem resposta' in t for t in texts))

    def test_leave_and_drag_clear_hover_and_redraw_preserves_hover(self):
        points = [P(NOW - 100, 500, 200, 0)]
        window, canvas, _ = self.make_window(ui.TrafficHistoryWindow, points)
        sample = window._chart.samples[0]

        window._on_motion(event(x=sample.x, y=150))
        self.assertEqual(window._hover_pos, (sample.x, 150))

        # Redraw while hovering re-renders the hover overlay automatically.
        canvas.create_oval.reset_mock()
        window.redraw()
        self.assertTrue(canvas.create_oval.called)

        # Starting a drag clears hover.
        canvas.delete.reset_mock()
        window._drag_start(event(x=sample.x, y=150))
        canvas.delete.assert_any_call('hover')
        window._drag_end(event(x=sample.x, y=150))

        # Leaving the canvas clears hover position and overlay.
        canvas.delete.reset_mock()
        window._on_leave(event())
        self.assertIsNone(window._hover_pos)
        canvas.delete.assert_any_call('hover')

        # Closing clears hover state.
        window._hover_pos = (sample.x, 150)
        window.close()
        self.assertIsNone(window._hover_pos)


if __name__ == '__main__':
    unittest.main()
