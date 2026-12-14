# PyInstaller spec: one folder, two console exes (the code hides its own
# console; a windowed exe behaves like pythonw, which fails to paint the
# layered Tk window — see sys_monitor.py hide_console_window).
# build.ps1 pre-generates comtypes.gen.UIAutomationClient in the venv so it
# can be bundled instead of generated at runtime.
from PyInstaller.utils.hooks import collect_submodules

hidden = collect_submodules('comtypes.gen') + ['comtypes.client', 'usage_limits_ui',
                                                'lhm_launcher', 'screen_side', 'tkinter.messagebox',
                                                'tkinter.colorchooser', 'tkinter.filedialog', 'tkinter.ttk',
                                                'disk_monitor', 'disk_etw', 'disk_ui',
                                                'net_etw', 'ip_history', 'ip_enrichment', 'ip_reputation', 'ip_report_ui',
                                                'country_flags', 'firewall_manager',
                                                'compact_mode', 'compact_mode_ui', 'ui_scale', 'ui_scale_ui']
common = dict(pathex=[SPECPATH], hiddenimports=hidden, excludes=['tests', 'backup'])

a_widget = Analysis(['sys_monitor.py'], **common)
a_tray = Analysis(['tray_monitor.py'], **common)
a_etw = Analysis(['disk_etw_main.py'], pathex=[SPECPATH], hiddenimports=['disk_etw', 'net_etw', 'firewall_manager', 'self_check', 'app_paths', 'version'],
                 excludes=['tests', 'backup', 'tkinter', 'psutil', 'comtypes'])

exe_widget = EXE(PYZ(a_widget.pure), a_widget.scripts, [], exclude_binaries=True,
                 name='SysMonitor', console=True)
exe_tray = EXE(PYZ(a_tray.pure), a_tray.scripts, [], exclude_binaries=True,
               name='SysMonitor-Bandeja', console=True)
exe_etw = EXE(PYZ(a_etw.pure), a_etw.scripts, [], exclude_binaries=True,
              name='SysMonitor-DiskIO', console=False)

coll = COLLECT(exe_widget, a_widget.binaries, a_widget.datas,
               exe_tray, a_tray.binaries, a_tray.datas,
               exe_etw, a_etw.binaries, a_etw.datas,
               name='SysMonitor')
