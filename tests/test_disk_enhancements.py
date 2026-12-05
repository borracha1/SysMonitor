"""Tests for SysMonitor 1.5.0 Disks enhancements: top I/O read+write, LHM disk temps,
space recommendations, folder scan, critical space toast, summary and scrollable DiskWindow UI."""
from pathlib import Path
import tempfile
import threading
import tkinter as tk
import unittest

import disk_monitor as dm
from disk_ui import DiskWindow
import top_processes as tp

GB = 1024 ** 3
MB = 1024 ** 2
PREFS = {'disk': (50, 75, 90), 'disk_space': (80, 90), 'colors': ('#5fb0ff', '#ff9d5f', '#ff6b6b')}


def vol(letter, total=100 * GB, used=40 * GB, label='Dados'):
    return dm.Volume(letter, label, total, used, None if total is None else total - used)


class TopIoDetailTests(unittest.TestCase):
    def test_sampler_splits_read_and_write_and_returns_top_5(self):
        now = [0.0]
        batches = [
            [tp.RawProc(i, 1, f'p{i}.exe', 0.0, MB, 0, 0) for i in range(1, 8)],
            [tp.RawProc(i, 1, f'p{i}.exe', 0.0, MB, i * 2000, i * 1000) for i in range(1, 8)],
        ]
        sampler = tp.ProcessSampler(reader=lambda: batches.pop(0), cpu_count=4, total_ram=8 * GB,
                                    clock=lambda: now[0])
        sampler.sample()
        now[0] = 2.0
        top = sampler.sample()
        # Existing top 3 io stays intact.
        self.assertEqual([e.name for e in top.io], ['p7.exe', 'p6.exe', 'p5.exe'])
        # Detailed top 5 has read, write and total separated.
        self.assertEqual(len(top.io_detail), 5)
        self.assertEqual([e.name for e in top.io_detail], ['p7.exe', 'p6.exe', 'p5.exe', 'p4.exe', 'p3.exe'])
        first = top.io_detail[0]
        self.assertAlmostEqual(first.read, 7000.0)
        self.assertAlmostEqual(first.write, 3500.0)
        self.assertAlmostEqual(first.total, 10500.0)


class LhmDiskTempTests(unittest.TestCase):
    TREE = {
        'Text': 'PC',
        'Children': [
            {
                'Text': 'CT1000P3SSD8',
                'ImageURL': 'images_icon/hdd.png',
                'Children': [{
                    'Text': 'Temperatures',
                    'Children': [
                        {'Text': 'Composite Temperature', 'SensorId': '/nvme/3/temperature/0', 'Value': '44,0 °C'},
                        {'Text': 'Warning Temperature', 'SensorId': '/nvme/3/temperature/10', 'Value': '84,0 °C'},
                        {'Text': 'Critical Temperature', 'SensorId': '/nvme/3/temperature/11', 'Value': '94,0 °C'},
                    ],
                }],
            },
            {
                'Text': 'WDC WD43PURZ-74BWPY0',
                'ImageURL': 'images_icon/hdd.png',
                'Children': [{
                    'Text': 'Temperatures',
                    'Children': [
                        {'Text': 'Temperature', 'SensorId': '/hdd/1/temperature/0', 'Value': '45.0 °C'},
                    ],
                }],
            },
            {
                'Text': 'SSD 1TB',
                'ImageURL': 'images_icon/hdd.png',
                'Children': [],
            },
        ],
    }

    def test_parses_composite_and_hdd_temps_ignoring_warning_and_critical(self):
        parsed = dm.parse_lhm_disk_temps(self.TREE)
        self.assertEqual(dm.match_disk_temp(3, 'CT1000P3SSD8', parsed), 44.0)
        self.assertEqual(dm.match_disk_temp(1, 'WDC WD43PURZ-74BWPY0', parsed), 45.0)
        self.assertIsNone(dm.match_disk_temp(0, 'SSD 1TB', parsed))

    def test_temp_color_thresholds(self):
        self.assertEqual(dm.disk_temp_color(44.0, '#fff', PREFS['colors']), '#fff')
        self.assertEqual(dm.disk_temp_color(50.0, '#fff', PREFS['colors']), '#ff9d5f')
        self.assertEqual(dm.disk_temp_color(60.0, '#fff', PREFS['colors']), '#ff6b6b')
        self.assertEqual(dm.disk_temp_color(None, '#fff', PREFS['colors']), '#fff')


class RecommendationAndSummaryTests(unittest.TestCase):
    def test_volume_percent_level_and_recommendation(self):
        snap = (
            dm.Disk(0, 'SSD 1', 10.0, 0.0, 0.0, (vol('D', 100 * GB, 50 * GB),), temp=38.0),
            dm.Disk(1, 'SSD 2', 20.0, 0.0, 0.0, (vol('C', 100 * GB, 84 * GB),), temp=52.0),
            dm.Disk(2, 'NVME', 30.0, 0.0, 0.0, (vol('G', 100 * GB, 93 * GB),), temp=61.0),
        )
        view = dm.disk_view(snap, PREFS, '#e6e6e6')
        self.assertEqual((view[0]['temp_text'], view[0]['temp_color']), ('38°C', '#e6e6e6'))
        self.assertEqual((view[1]['temp_text'], view[1]['temp_color']), ('52°C', '#ff9d5f'))
        self.assertEqual((view[2]['temp_text'], view[2]['temp_color']), ('61°C', '#ff6b6b'))

        v_ok = view[0]['volumes'][0]
        v_warn = view[1]['volumes'][0]
        v_high = view[2]['volumes'][0]
        self.assertEqual((v_ok['percent_text'], v_ok['space_level'], v_ok['recommendation']), ('50%', 'none', ''))
        self.assertEqual((v_warn['percent_text'], v_warn['space_level']), ('84%', 'warning'))
        self.assertIn('Quase cheio', v_warn['recommendation'])
        self.assertEqual((v_high['percent_text'], v_high['space_level']), ('93%', 'high'))
        self.assertIn('Espaço crítico', v_high['recommendation'])

        text, color = dm.disk_summary(view, PREFS['colors'], '#8a8f96')
        self.assertIn('G:', text)
        self.assertIn('93%', text)
        self.assertEqual(color, '#ff6b6b')

    def test_summary_for_warning_only_and_healthy(self):
        warn_snap = (dm.Disk(0, 'SSD', 5.0, 0.0, 0.0, (vol('C', 100 * GB, 83 * GB),)),)
        text, color = dm.disk_summary(dm.disk_view(warn_snap, PREFS, '#e6e6e6'), PREFS['colors'], '#8a8f96')
        self.assertIn('C:', text)
        self.assertEqual(color, '#ff9d5f')

        ok_snap = (dm.Disk(0, 'SSD', 5.0, 0.0, 0.0, (vol('C', 100 * GB, 40 * GB),)),)
        text, color = dm.disk_summary(dm.disk_view(ok_snap, PREFS, '#e6e6e6'), PREFS['colors'], '#8a8f96')
        self.assertIn('saudável', text)
        self.assertEqual(color, '#8a8f96')


class LargestFoldersTests(unittest.TestCase):
    def test_scans_and_sorts_top_level_folders_by_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'pequena').mkdir()
            (root / 'pequena' / 'a.bin').write_bytes(b'x' * 200)
            (root / 'grande').mkdir()
            (root / 'grande' / 'sub').mkdir()
            (root / 'grande' / 'sub' / 'b.bin').write_bytes(b'x' * 5000)
            (root / 'media').mkdir()
            (root / 'media' / 'c.bin').write_bytes(b'x' * 1200)
            entries, partial = dm.scan_largest_folders(str(root), limit=2)
            self.assertFalse(partial)
            self.assertEqual([Path(path).name for path, _ in entries], ['grande', 'media'])
            self.assertEqual([size for _, size in entries], [5000, 1200])

    def test_cancel_stops_scan_early(self):
        cancel = threading.Event()
        cancel.set()
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'pasta').mkdir()
            entries, partial = dm.scan_largest_folders(tmp, cancel=cancel)
            self.assertTrue(partial)
            self.assertEqual(entries, [])

    def test_validate_drive_letter(self):
        self.assertEqual(dm.validate_drive_letter('c'), 'C')
        self.assertEqual(dm.validate_drive_letter('G'), 'G')
        for bad in ('', 'C:', 'CD', '../C', '1', None):
            self.assertIsNone(dm.validate_drive_letter(bad))


class DiskSpaceNotifierTests(unittest.TestCase):
    def test_notifies_once_at_high_and_resets_after_hysteresis(self):
        sent = []
        now = [100.0]
        notifier = dm.DiskSpaceNotifier(notifier=lambda title, msg: sent.append((title, msg)),
                                        prefs_fn=lambda: PREFS, clock=lambda: now[0])
        # Below high: no toast.
        notifier.check((dm.Disk(0, 'SSD', 0.0, 0.0, 0.0, (vol('C', 100 * GB, 85 * GB),)),))
        self.assertEqual(sent, [])

        # Crosses high (92%): fires once.
        notifier.check((dm.Disk(0, 'SSD', 0.0, 0.0, 0.0, (vol('C', 100 * GB, 92 * GB),)),))
        self.assertEqual(len(sent), 1)
        self.assertIn('C:', sent[0][1])

        # Stays high or dips slightly (88% > 90-3): no duplicate.
        now[0] = 200.0
        notifier.check((dm.Disk(0, 'SSD', 0.0, 0.0, 0.0, (vol('C', 100 * GB, 93 * GB),)),))
        notifier.check((dm.Disk(0, 'SSD', 0.0, 0.0, 0.0, (vol('C', 100 * GB, 88 * GB),)),))
        notifier.check((dm.Disk(0, 'SSD', 0.0, 0.0, 0.0, (vol('C', 100 * GB, 91 * GB),)),))
        self.assertEqual(len(sent), 1)

        # Drops below hysteresis (85% < 87%) and rises again: notifies again.
        notifier.check((dm.Disk(0, 'SSD', 0.0, 0.0, 0.0, (vol('C', 100 * GB, 85 * GB),)),))
        notifier.check((dm.Disk(0, 'SSD', 0.0, 0.0, 0.0, (vol('C', 100 * GB, 91 * GB),)),))
        self.assertEqual(len(sent), 2)

    def test_disabled_notifier_sends_nothing(self):
        sent = []
        notifier = dm.DiskSpaceNotifier(notifier=lambda t, m: sent.append((t, m)),
                                        prefs_fn=lambda: PREFS, enabled=False)
        notifier.check((dm.Disk(0, 'SSD', 0.0, 0.0, 0.0, (vol('C', 100 * GB, 95 * GB),)),))
        self.assertEqual(sent, [])


class FakeTopProcesses:
    def __init__(self, snap=None):
        self._snap = snap
        self.active_calls = []

    def set_active(self, owner, active):
        self.active_calls.append(active)

    def snapshot(self):
        return self._snap


class EnhancedDiskWindowTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.opened = []
        self.cleaned = []
        self.storage_opened = []
        self.resmon_opened = []

        class Mon:
            def __init__(self, value):
                self.value = value
            def snapshot(self):
                return self.value

        self.monitor = Mon((
            dm.Disk(0, 'Samsung 980 PRO', 45.0, 2 * MB, 512 * 1024,
                    (vol('C', 500 * GB, 460 * GB, 'Sistema'),), temp=49.0),
            dm.Disk(1, 'HD-4TB', 5.0, 0.0, 0.0,
                    (vol('D', 4000 * GB, 1000 * GB, 'Dados'),), temp=41.0),
        ))
        self.top_proc = FakeTopProcesses(tp.TopLists(
            [], [], [],
            (tp.DiskIoEntry('chrome.exe', 12 * MB, 2 * MB, 14 * MB),
             tp.DiskIoEntry('steam.exe', 1 * MB, 5 * MB, 6 * MB)),
        ))
        self.ui = DiskWindow(
            self.root, self.monitor, lambda: PREFS,
            open_volume=self.opened.append,
            work_area=lambda: (0, 0, 1920, 1040),
            top_processes=self.top_proc,
            open_cleanup=self.cleaned.append,
            open_storage=lambda: self.storage_opened.append(True),
            open_resmon=lambda: self.resmon_opened.append(True),
            scan_folders=lambda root, **kw: ([('C:\\Games', 120 * GB), ('C:\\Users', 80 * GB)], False),
        )

    def tearDown(self):
        self.ui.close()
        self.root.destroy()

    def test_shows_summary_temp_percent_recommendation_and_top_processes(self):
        self.ui.show()
        self.assertEqual(self.top_proc.active_calls, [True])
        self.assertIn('C:', self.ui.summary_label.cget('text'))
        self.assertEqual(self.ui.blocks[0]['temp'].cget('text'), '49°C')
        self.assertEqual(self.ui.blocks[0]['volumes'][0]['percent'].cget('text'), '92%')
        # C: is at 92% -> recommendation visible with cleanup, folders and storage buttons.
        rec_c = self.ui.blocks[0]['volumes'][0]['rec_frame']
        self.assertTrue(rec_c.winfo_manager())
        # D: is at 25% -> recommendation hidden.
        rec_d = self.ui.blocks[1]['volumes'][0]['rec_frame']
        self.assertFalse(rec_d.winfo_manager())

        # Process section displays top I/O entries.
        proc_names = [row['name'].cget('text') for row in self.ui.proc_rows if row['frame'].winfo_manager()]
        self.assertEqual(proc_names, ['chrome.exe', 'steam.exe'])

        # Actions fire injected callbacks.
        self.ui.blocks[0]['volumes'][0]['cleanup_btn'].invoke()
        self.ui.blocks[0]['volumes'][0]['storage_btn'].invoke()
        self.ui.resmon_btn.invoke()
        self.assertEqual(self.cleaned, ['C'])
        self.assertEqual(self.storage_opened, [True])
        self.assertEqual(self.resmon_opened, [True])

        # Closing deactivates TopProcessesMonitor.
        self.ui.close()
        self.assertEqual(self.top_proc.active_calls, [True, False])

    def test_scan_largest_folders_displays_inline_results(self):
        self.ui.show()
        self.ui.blocks[0]['volumes'][0]['scan_btn'].invoke()
        # Wait briefly for worker thread to finish and drain on Tk thread.
        for _ in range(30):
            self.ui._drain_scan_results()
            self.root.update()
            if self.ui._folder_results.get('C') is not None:
                break
            self.root.after(20)
        self.assertIsNotNone(self.ui._folder_results.get('C'))
        self.assertEqual(self.ui._folder_results['C'][0][0][0], 'C:\\Games')


if __name__ == '__main__':
    unittest.main()
