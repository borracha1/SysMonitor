"""Tests for SysMonitor 1.5.1: /ssd/ LHM temperature regression + per-disk ETW helper & UI."""
import ctypes
from pathlib import Path
import struct
import subprocess
import tempfile
import tkinter as tk
import unittest
import xml.etree.ElementTree as ET

import disk_monitor as dm
from disk_ui import DiskWindow
import top_processes as tp

GB = 1024 ** 3
MB = 1024 ** 2
PREFS = {'disk': (50, 75, 90), 'disk_space': (80, 90), 'colors': ('#5fb0ff', '#ff9d5f', '#ff6b6b')}
ROOT = Path(__file__).resolve().parents[1]


class SsdTempRegressionTests(unittest.TestCase):
    def test_bug_2026_12_06_sata_ssd_slash_ssd_sensor_is_parsed(self):
        tree = {
            'Text': 'PC',
            'Children': [{
                'Text': 'SSD 1TB ',
                'HardwareId': '/ssd/0',
                'ImageURL': 'images_icon/hdd.png',
                'Children': [{
                    'Text': 'Temperatures',
                    'Children': [
                        {'Text': 'Temperature', 'SensorId': '/ssd/0/temperature/0', 'Value': '40.0 °C'},
                    ],
                }],
            }],
        }
        parsed = dm.parse_lhm_disk_temps(tree)
        self.assertEqual(dm.match_disk_temp(0, 'SSD 1TB', parsed), 40.0)

    def test_bug_2026_12_06_transient_lhm_temp_timeout_keeps_last_known_temps(self):
        # Single transient LHM timeout during heavy disk I/O must not wipe all disk temps.
        good = {'by_model': {'ssd 1tb': 40.0}, 'by_index': {0: 40.0}}
        seq = iter([good, None, None, good, None, None, None, None, None, None])

        class FakeCounters:
            def read(self, letters):
                return {'0 J:': {'idle': 5.0, 'read': 1024.0, 'write': 0.0}}

        logs = []
        src = dm.DiskSource(
            counters=FakeCounters(),
            volumes=lambda: {'J': dm.Volume('J', 'SSD', 1000 * GB, 500 * GB, 500 * GB)},
            model=lambda idx: 'SSD 1TB',
            space_every=1,
            log=logs.append,
            temps=lambda: next(seq),
        )
        # 1st poll succeeds -> 40°C
        self.assertEqual(src.read()[0].temp, 40.0)
        # 2 transient failures -> keep last known 40°C
        self.assertEqual(src.read()[0].temp, 40.0)
        self.assertEqual(src.read()[0].temp, 40.0)
        # Recovers -> still 40°C
        self.assertEqual(src.read()[0].temp, 40.0)
        # 6 consecutive failures (LHM actually stopped) -> eventually clears stale temp
        for _ in range(5):
            self.assertEqual(src.read()[0].temp, 40.0)
        self.assertIsNone(src.read()[0].temp)
        self.assertTrue(any('temp' in m.lower() or 'lhm' in m.lower() for m in logs))


class DiskEtwPureTests(unittest.TestCase):
    def test_win32_x64_struct_sizes_match_sdk(self):
        import disk_etw as etw
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assertEqual(ctypes.sizeof(etw.WNODE_HEADER), 48)
            self.assertEqual(ctypes.sizeof(etw.EVENT_TRACE_PROPERTIES), 120)
            self.assertEqual(ctypes.sizeof(etw.EVENT_HEADER), 80)
            self.assertEqual(ctypes.sizeof(etw.EVENT_RECORD), 112)
            self.assertEqual(ctypes.sizeof(etw.EVENT_TRACE), 88)
            self.assertEqual(ctypes.sizeof(etw.TRACE_LOGFILE_HEADER), 280)
            self.assertEqual(ctypes.sizeof(etw.EVENT_TRACE_LOGFILEW), 448)

    def test_parse_disk_io_payload_read_write_and_dpc_thread_resolution(self):
        import disk_etw as etw
        # v3 payload (52 bytes): DiskNumber=1, IrpFlags=0, TransferSize=65536, ..., IssuingThreadId=777
        payload = struct.pack('<IIIIqQQQI', 1, 0, 65536, 0, 0, 0, 0, 0, 777)
        self.assertEqual(etw.parse_disk_io_payload(10, 4242, payload), (1, 4242, False, 65536))
        self.assertEqual(etw.parse_disk_io_payload(11, 0xFFFFFFFF, payload, resolve_tid=lambda tid: 9001 if tid == 777 else 0),
                         (1, 9001, True, 65536))
        self.assertIsNone(etw.parse_disk_io_payload(99, 4242, payload))
        self.assertIsNone(etw.parse_disk_io_payload(10, 4242, b'\x00' * 8))

    def test_aggregator_computes_per_disk_and_global_top_with_drives(self):
        import disk_etw as etw
        names = {100: 'Veeam.exe', 200: 'svchost.exe', 201: 'SVCHOST.EXE', 4: 'System'}
        agg = etw.DiskIoAggregator(window_s=2.0, name_resolver=lambda pid: names.get(pid, f'PID {pid}'))
        agg.record(1, 100, False, 4 * MB, now=10.0)
        agg.record(1, 100, True, 2 * MB, now=10.5)
        agg.record(4, 200, False, 10 * MB, now=10.2)
        agg.record(1, 201, True, 1 * MB, now=10.4)
        snap = agg.snapshot(now=11.0)
        # Disk 1: Veeam.exe = (4+2)MB / 2s = 3 MB/s; svchost.exe = 1MB / 2s = 0.5 MB/s
        self.assertEqual([e['name'] for e in snap['by_disk']['1']], ['Veeam.exe', 'svchost.exe'])
        self.assertAlmostEqual(snap['by_disk']['1'][0]['read'], 2 * MB)
        self.assertAlmostEqual(snap['by_disk']['1'][0]['write'], 1 * MB)
        # Global top: svchost.exe used disks [4, 1], Veeam.exe used [1]
        self.assertEqual([e['name'] for e in snap['top']], ['svchost.exe', 'Veeam.exe'])
        self.assertEqual(set(snap['top'][0]['disks']), {1, 4})
        self.assertEqual(snap['top'][1]['disks'], [1])
        # Old events expire after window_s.
        empty = agg.snapshot(now=15.0)
        self.assertEqual(empty['by_disk'], {})
        self.assertEqual(empty['top'], [])

    def test_http_server_serves_snapshot_and_activates_session_on_demand(self):
        import disk_etw as etw
        states = []

        class FakeCollector:
            def start(self):
                states.append('start')
            def stop(self):
                states.append('stop')
            def snapshot(self):
                return {'by_disk': {'1': [{'name': 'veeam.exe', 'read': 1000.0, 'write': 500.0, 'total': 1500.0}]},
                        'top': [{'name': 'veeam.exe', 'read': 1000.0, 'write': 500.0, 'total': 1500.0, 'disks': [1]}]}

        srv = etw.DiskEtwServer(collector=FakeCollector(), port=0, idle_stop_s=0.2)
        srv.start()
        try:
            url = f'http://127.0.0.1:{srv.port}/disk-io'
            data = etw.fetch_disk_etw(url=url, timeout=1.0)
            self.assertIsNotNone(data)
            self.assertTrue(data['ok'])
            self.assertEqual(data['top'][0]['name'], 'veeam.exe')
            self.assertIn('start', states)
        finally:
            srv.stop()
        self.assertIn('stop', states)


class DiskWindowPerDiskUiTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()

        class Mon:
            def snapshot(self):
                return (
                    dm.Disk(1, 'WDC WD43PURZ', 98.0, 2 * MB, 128 * 1024,
                            (dm.Volume('D', 'HD-4TB', 3600 * GB, 1800 * GB, 1800 * GB),), temp=46.0),
                    dm.Disk(4, 'Samsung 980 PRO', 66.0, 86 * MB, 12 * MB,
                            (dm.Volume('C', '', 500 * GB, 350 * GB, 150 * GB),), temp=51.0),
                )

        self.mon = Mon()
        self.etw_data = {
            'ok': True,
            'by_disk': {
                '1': [{'name': 'Veeam.EndPoint.Service.exe', 'read': 2 * MB, 'write': 128 * 1024, 'total': 2 * MB + 128 * 1024}],
                '4': [{'name': 'svchost.exe', 'read': 86 * MB, 'write': 12 * MB, 'total': 98 * MB}],
            },
            'top': [
                {'name': 'svchost.exe', 'read': 86 * MB, 'write': 12 * MB, 'total': 98 * MB, 'disks': [4]},
                {'name': 'Veeam.EndPoint.Service.exe', 'read': 2 * MB, 'write': 128 * 1024, 'total': 2 * MB + 128 * 1024, 'disks': [1]},
            ],
        }
        self.top_fallback = type('TP', (), {
            'set_active': lambda self, o, a: None,
            'snapshot': lambda self: tp.TopLists([], [], [], (tp.DiskIoEntry('fallback.exe', MB, 0, MB),)),
        })()

    def tearDown(self):
        self.root.destroy()

    def test_shows_per_disk_users_on_cards_and_drive_letters_in_process_list(self):
        win = DiskWindow(
            self.root, self.mon, lambda: PREFS,
            work_area=lambda: (0, 0, 1920, 1040),
            top_processes=self.top_fallback,
            etw_snapshot=lambda: self.etw_data,
        )
        try:
            win.show()
            # Disk 1 (98%) card highlights its active program.
            d1_users = win.blocks[0]['users'].cget('text')
            self.assertIn('Veeam.EndPoint.Service.exe', d1_users)
            self.assertEqual(win.blocks[0]['users'].cget('fg'), '#ff6b6b')
            # Process list shows drive letters [C:], [D:] and ETW subtitle.
            self.assertIn('por disco', win._proc_sub_lbl.cget('text'))
            shown = [(r['name'].cget('text'), r['disks'].cget('text')) for r in win.proc_rows if r['frame'].winfo_manager()]
            self.assertEqual(shown, [('svchost.exe', 'C:'), ('Veeam.EndPoint.Service.exe', 'D:')])
            self.assertFalse(win.enable_etw_btn.winfo_manager())
        finally:
            win.close()

    def test_falls_back_when_etw_offline_and_shows_activate_button(self):
        activated = []
        win = DiskWindow(
            self.root, self.mon, lambda: PREFS,
            work_area=lambda: (0, 0, 1920, 1040),
            top_processes=self.top_fallback,
            etw_snapshot=lambda: None,
            enable_etw=lambda: activated.append(True),
        )
        try:
            win.show()
            self.assertIn('aprox.', win._proc_sub_lbl.cget('text'))
            self.assertTrue(win.enable_etw_btn.winfo_manager())
            win.enable_etw_btn.invoke()
            self.assertEqual(activated, [True])
        finally:
            win.close()

    def test_bug_2026_12_06_temp_label_packed_before_title_so_it_never_clips(self):
        long_etw = {
            'ok': True,
            'by_disk': {
                '1': [
                    {'name': 'VeryLongProcessNameThatCouldExpandCardWidth.exe', 'read': 50 * MB, 'write': 10 * MB, 'total': 60 * MB},
                    {'name': 'AnotherVeryLongBackgroundBackupService.exe', 'read': 20 * MB, 'write': 5 * MB, 'total': 25 * MB},
                ],
            },
            'top': [{'name': 'VeryLongProcessNameThatCouldExpandCardWidth.exe', 'read': 50 * MB, 'write': 10 * MB, 'total': 60 * MB, 'disks': [1]}],
        }
        win = DiskWindow(
            self.root, self.mon, lambda: PREFS,
            work_area=lambda: (0, 0, 1920, 1040),
            top_processes=self.top_fallback,
            etw_snapshot=lambda: long_etw,
        )
        try:
            win.show()
            self.root.update()
            header = win.blocks[0]['temp'].master
            # temp must be packed BEFORE title so Tk never squeezes temp out when narrowing.
            self.assertIs(header.pack_slaves()[0], win.blocks[0]['temp'])
            self.assertGreater(int(win.blocks[0]['users'].cget('wraplength')), 0)
        finally:
            win.close()


class EtwTaskXmlTests(unittest.TestCase):
    def test_bug_2026_12_06_etw_task_uses_silent_windowless_exe(self):
        NS = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'etw.xml'
            res = subprocess.run(
                ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                 str(ROOT / 'installer' / 'util-instalador.ps1'),
                 '-Acao', 'CriarTarefaEtw', '-LhmDir', r'C:\Program Files\SysMonitor\app',
                 '-UserId', 'S-1-5-21-1-2-3-1001', '-SomenteGerar', str(out)],
                capture_output=True, text=True, errors='replace', timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            task = ET.fromstring(out.read_text(encoding='utf-8'))
            self.assertEqual(task.find('t:Principals/t:Principal/t:RunLevel', NS).text, 'HighestAvailable')
            self.assertEqual(task.find('t:Actions/t:Exec/t:Command', NS).text,
                             r'C:\Program Files\SysMonitor\app\SysMonitor-DiskIO.exe')
        # SysMonitor.spec must build SysMonitor-DiskIO with console=False (no black terminal window).
        spec_text = (ROOT / 'SysMonitor.spec').read_text(encoding='utf-8')
        self.assertIn("name='SysMonitor-DiskIO'", spec_text)
        self.assertIn('console=False', spec_text)
        # Entry point script supports --verificar.
        check = subprocess.run([__import__('sys').executable, 'disk_etw_main.py', '--verificar'],
                               cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn('SysMonitor 1.6.0 (disk-io)', check.stdout)


class DiskHeaderLettersAndFilterTests(unittest.TestCase):
    def _sample_view(self):
        snap = (
            dm.Disk(0, 'SSD 1TB', 0.0, 0.0, 0.0,
                    (dm.Volume('J', 'SSD-1TB', 1000 * GB, 470 * GB, 530 * GB),), temp=40.0),
            dm.Disk(1, 'WDC WD43PURZ', 95.0, 2 * MB, 0.0,
                    (dm.Volume('D', 'HD-4TB', 3600 * GB, 1800 * GB, 1800 * GB),), temp=46.0),
            dm.Disk(3, 'CT1000P3SSD8', 8.0, 10 * MB, 16 * MB,
                    (dm.Volume('G', 'NVME-1TB', 1000 * GB, 930 * GB, 70 * GB),), temp=45.0),
            dm.Disk(4, 'Samsung SSD 980 PRO', None, None, None,
                    (dm.Volume('C', '', 500 * GB, 370 * GB, 130 * GB),), temp=51.0),
        )
        return dm.disk_view(snap, PREFS, '#e6e6e6')

    def test_header_includes_drive_letters_next_to_disk_number(self):
        view = self._sample_view()
        self.assertEqual(view[0]['title'], 'Disco 0 (J:) · SSD 1TB')
        self.assertEqual(view[1]['title'], 'Disco 1 (D:) · WDC WD43PURZ')
        self.assertEqual(view[3]['title'], 'Disco 4 (C:) · Samsung SSD 980 PRO')

    def test_filter_by_name_letter_space_and_usage_and_sort(self):
        view = self._sample_view()
        # Text filter matches drive letter, model or volume label
        self.assertEqual([d['key'][0] for d in dm.filter_and_sort_disks(view, query='g:')], [3])
        self.assertEqual([d['key'][0] for d in dm.filter_and_sort_disks(view, query='nvme')], [3])
        self.assertEqual([d['key'][0] for d in dm.filter_and_sort_disks(view, query='samsung')], [4])
        # Space filter (>= 75% -> only G: at 93%)
        self.assertEqual([d['key'][0] for d in dm.filter_and_sort_disks(view, min_space=75)], [3])
        # Usage filter ('active' -> D: 95%, G: 8%; >= 50% -> D: 95%)
        self.assertEqual([d['key'][0] for d in dm.filter_and_sort_disks(view, min_usage='active')], [1, 3])
        self.assertEqual([d['key'][0] for d in dm.filter_and_sort_disks(view, min_usage=50)], [1])
        # Sort by drive letter A-Z (C, D, G, J) and Z-A
        self.assertEqual([d['key'][0] for d in dm.filter_and_sort_disks(view, sort_by='letter')], [4, 1, 3, 0])
        self.assertEqual([d['key'][0] for d in dm.filter_and_sort_disks(view, sort_by='letter', descending=True)],
                         [0, 3, 1, 4])
        # Sort by name A-Z
        self.assertEqual([d['key'][0] for d in dm.filter_and_sort_disks(view, sort_by='name')], [3, 4, 0, 1])
        # Sort by space descending (93%, 74%, 50%, 47%)
        self.assertEqual([d['key'][0] for d in dm.filter_and_sort_disks(view, sort_by='space', descending=True)],
                         [3, 4, 1, 0])
        # Sort by usage descending (95%, 8%, 0%, None last)
        self.assertEqual([d['key'][0] for d in dm.filter_and_sort_disks(view, sort_by='usage', descending=True)],
                         [1, 3, 0, 4])

    def test_disk_window_interactive_filters_and_sort(self):
        root = tk.Tk()
        root.withdraw()
        try:
            snap = (
                dm.Disk(0, 'SSD 1TB', 0.0, 0.0, 0.0,
                        (dm.Volume('J', 'SSD-1TB', 1000 * GB, 470 * GB, 530 * GB),), temp=40.0),
                dm.Disk(1, 'WDC WD43PURZ', 95.0, 2 * MB, 0.0,
                        (dm.Volume('D', 'HD-4TB', 3600 * GB, 1800 * GB, 1800 * GB),), temp=46.0),
                dm.Disk(3, 'CT1000P3SSD8', 8.0, 10 * MB, 16 * MB,
                        (dm.Volume('G', 'NVME-1TB', 1000 * GB, 930 * GB, 70 * GB),), temp=45.0),
            )
            mon = type('M', (), {'snapshot': lambda self: snap})()
            win = DiskWindow(root, mon, lambda: PREFS, work_area=lambda: (0, 0, 1920, 1040))
            try:
                win.show()
                self.assertEqual(len(win.blocks), 3)
                self.assertIn('(J:)', win.blocks[0]['title'].cget('text'))

                # Sort by drive letter ascending -> D:, G:, J:
                win.set_sort('letter')
                self.assertEqual([b['title'].cget('text') for b in win.blocks], [
                    'Disco 1 (D:) · WDC WD43PURZ',
                    'Disco 3 (G:) · CT1000P3SSD8',
                    'Disco 0 (J:) · SSD 1TB',
                ])
                self.assertIn('↑', win.sort_buttons['letter'].cget('text'))
                # Click again -> descending -> J:, G:, D:
                win.set_sort('letter')
                self.assertEqual(win.blocks[0]['title'].cget('text'), 'Disco 0 (J:) · SSD 1TB')
                self.assertIn('↓', win.sort_buttons['letter'].cget('text'))

                # Sort by space descending -> G: (93%) first
                win.set_sort('space')
                self.assertEqual(win.blocks[0]['title'].cget('text'), 'Disco 3 (G:) · CT1000P3SSD8')
                self.assertIn('↓', win.sort_buttons['space'].cget('text'))
                # Click again -> ascending -> J: (47%) first
                win.set_sort('space')
                self.assertEqual(win.blocks[0]['title'].cget('text'), 'Disco 0 (J:) · SSD 1TB')
                self.assertIn('↑', win.sort_buttons['space'].cget('text'))

                # Sort by usage descending -> D: (95%) first
                win.set_sort('usage')
                self.assertEqual(win.blocks[0]['title'].cget('text'), 'Disco 1 (D:) · WDC WD43PURZ')

                # Filter by text via entry StringVar
                win._search_var.set('nvme')
                self.assertEqual(len(win.blocks), 1)
                self.assertIn('1 de 3 visíveis', win.summary_label.cget('text'))

                # No matches -> friendly filtered empty message
                win._search_var.set('nao-existe-xyz')
                self.assertEqual(len(win.blocks), 0)
                self.assertIn('filtros', win.empty.cget('text'))

                # Clear filters restores all 3 disks in index order
                win.clear_filters()
                self.assertEqual(len(win.blocks), 3)
                self.assertEqual(win.blocks[0]['title'].cget('text'), 'Disco 0 (J:) · SSD 1TB')
            finally:
                win.close()
        finally:
            root.destroy()


if __name__ == '__main__':
    unittest.main()
