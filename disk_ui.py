"""The disks window: summary, scrollable physical disk cards with temperature, space alerts,
on-demand largest-folder scan and live top I/O processes."""
import os
import subprocess
import threading
import tkinter as tk

from disk_monitor import (disk_summary, disk_view, fmt_rate, fmt_size,
                          scan_largest_folders, validate_drive_letter)
from traffic_history_ui import BG, FG, bring_window_to_front, centered_geometry, pointer_work_area
from ui_scale import clamp_details_scale, scaled_pt, scaled_px

REFRESH_MS = 1000
BAR_WIDTH, BAR_HEIGHT = 140, 10
ACT_BAR_WIDTH, ACT_BAR_HEIGHT = 84, 8
CARD_BG = '#1e2126'
CARD_BORDER = '#2c3038'
REC_BG = '#252328'
BTN_BG = '#2b3038'
BTN_ACTIVE = '#3a424d'
TROUGH = '#33373d'
IDLE_BAR = '#5a6573'
READ_ARROW = '#5fb0ff'
WRITE_ARROW = '#ff9d5f'
DIM_FG = '#8a8f96'
PROC_SLOTS = 5
FOLDER_SLOTS = 6


def _open_in_explorer(letter):
    valid = validate_drive_letter(letter)
    if valid is None:
        return
    try:
        os.startfile(f'{valid}:\\')
    except OSError:
        pass


def _open_folder(path):
    if not path or not os.path.isdir(path):
        return
    try:
        os.startfile(path)
    except OSError:
        pass


def _open_cleanup(letter):
    valid = validate_drive_letter(letter)
    if valid is None:
        return
    try:
        subprocess.Popen(['cleanmgr.exe', '/d', valid])
    except OSError:
        pass


def _open_storage():
    try:
        os.startfile('ms-settings:storagesense')
    except OSError:
        pass


def _open_resmon():
    try:
        subprocess.Popen(['resmon.exe'])
    except OSError:
        pass


def _action_button(parent, text, command, font_pt=8):
    return tk.Button(
        parent, text=text, command=command,
        fg=FG, bg=BTN_BG, activebackground=BTN_ACTIVE, activeforeground=FG,
        relief='flat', bd=0, padx=7, pady=1, font=('Segoe UI', font_pt), cursor='hand2',
    )


class DiskWindow:
    title = 'SysMonitor · Discos'

    def __init__(self, master, monitor, prefs, open_volume=None, work_area=None,
                 top_processes=None, open_cleanup=None, open_storage=None, open_resmon=None,
                 open_folder=None, scan_folders=None, scale_fn=None):
        self.master = master
        self.monitor = monitor
        self.prefs = prefs
        self.open_volume = open_volume or _open_in_explorer
        self.open_folder = open_folder or _open_folder
        self.open_cleanup = open_cleanup or _open_cleanup
        self.open_storage = open_storage or _open_storage
        self.open_resmon = open_resmon or _open_resmon
        self.scan_folders = scan_folders or scan_largest_folders
        self.work_area = work_area or pointer_work_area
        self.top_processes = top_processes
        self.scale_fn = scale_fn or (lambda: 100)
        self._last_scale = 100
        self.window = None
        self.summary_label = None
        self._hint_label = None
        self._proc_title_lbl = None
        self._proc_sub_lbl = None
        self._canvas = None
        self._canvas_win = None
        self._scrollbar = None
        self._scroll_shown = False
        self.body = None
        self.empty = None
        self.blocks = []
        self.proc_rows = []
        self._proc_empty = None
        self.resmon_btn = None
        self._keys = None
        self._after_id = None
        self._raise_id = None
        self._scan_cancels = {}
        self._scan_lock = threading.Lock()
        self._scan_done = {}  # letter -> (entries, partial, cancel)
        self._scan_poll_id = None
        self._folder_results = {}  # letter -> (entries, partial)
        self._folder_scanning = set()

    def _scale(self):
        return clamp_details_scale(self.scale_fn())

    def _pt(self, base):
        return scaled_pt(base, self._scale())

    def _px(self, base):
        return scaled_px(base, self._scale())

    def apply_scale(self):
        if self.window is None or not self.window.winfo_exists():
            return
        scale = self._scale()
        self._last_scale = scale
        pt8, pt9, pt10 = scaled_pt(8, scale), scaled_pt(9, scale), scaled_pt(10, scale)
        if self.summary_label is not None:
            self.summary_label.config(font=('Segoe UI', pt9, 'bold'))
        if self._hint_label is not None:
            self._hint_label.config(font=('Segoe UI', pt8))
        if self.empty is not None:
            self.empty.config(font=('Segoe UI', pt10))
        if self._proc_title_lbl is not None:
            self._proc_title_lbl.config(font=('Segoe UI', pt9, 'bold'))
        if self._proc_sub_lbl is not None:
            self._proc_sub_lbl.config(font=('Segoe UI', pt8))
        if self.resmon_btn is not None:
            self.resmon_btn.config(font=('Segoe UI', pt8))
        if self._proc_empty is not None:
            self._proc_empty.config(font=('Segoe UI', pt8))
        for row in self.proc_rows:
            row['name'].config(font=('Segoe UI', pt9))
            row['read_arrow'].config(font=('Segoe UI', pt8, 'bold'))
            row['read'].config(font=('Segoe UI', pt8))
            row['write_arrow'].config(font=('Segoe UI', pt8, 'bold'))
            row['write'].config(font=('Segoe UI', pt8))
        self._keys = None
        self.refresh()
        self.window.update_idletasks()
        work = self.work_area() or (0, 0, self.master.winfo_screenwidth(), self.master.winfo_screenheight())
        work_w = max(480, work[2] - work[0])
        work_h = max(360, work[3] - work[1])
        req_w = min(int(work_w * 0.92), max(self._px(580), self.body.winfo_reqwidth() + 44))
        chrome_h = self._top_bar.winfo_reqheight() + self._proc_card.winfo_reqheight() + 34
        win_h = min(int(work_h * 0.84), max(280, self.body.winfo_reqheight() + chrome_h))
        self.window.geometry(f'{req_w}x{win_h}')
        self._sync_scroll()

    def _schedule_raise(self):
        if self.window is None:
            return
        if self._raise_id is not None:
            try:
                self.window.after_cancel(self._raise_id)
            except tk.TclError:
                pass
        self._raise_id = self.window.after_idle(self._ensure_front)

    def _ensure_front(self):
        self._raise_id = None
        if self.window is not None and self.window.winfo_exists():
            bring_window_to_front(self.window)

    def _cancel_all_scans(self):
        for evt in self._scan_cancels.values():
            evt.set()
        self._scan_cancels.clear()
        self._folder_scanning.clear()
        with self._scan_lock:
            self._scan_done.clear()

    def show(self):
        if self.window is not None and self.window.winfo_exists():
            bring_window_to_front(self.window)
            self._schedule_raise()
            self.refresh()
            return
        window = self.window = tk.Toplevel(self.master)
        window.withdraw()
        window.title(self.title)
        window.configure(bg=BG)
        window.protocol('WM_DELETE_WINDOW', self.close)
        window.bind('<Escape>', lambda event: self.close())
        window.bind('<MouseWheel>', self._on_mousewheel)

        self._last_scale = self._scale()
        pt8, pt9, pt10 = self._pt(8), self._pt(9), self._pt(10)

        # Top summary bar (always visible)
        top_bar = tk.Frame(window, bg=BG)
        top_bar.pack(fill='x', padx=14, pady=(10, 4))
        self._top_bar = top_bar
        self.summary_label = tk.Label(top_bar, text='', fg=DIM_FG, bg=BG,
                                      font=('Segoe UI', pt9, 'bold'), anchor='w')
        self.summary_label.pack(side='left', fill='x', expand=True)
        self._hint_label = tk.Label(top_bar, text='Duplo clique ou "Abrir" para explorar', fg=DIM_FG, bg=BG,
                                    font=('Segoe UI', pt8))
        self._hint_label.pack(side='right')

        # Scrollable middle region for disk cards
        scroll_host = tk.Frame(window, bg=BG)
        scroll_host.pack(fill='both', expand=True, padx=14, pady=(4, 4))
        self._canvas = tk.Canvas(scroll_host, bg=BG, highlightthickness=0, bd=0)
        self._scrollbar = tk.Scrollbar(scroll_host, orient='vertical', command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=self._scrollbar.set)
        self._canvas.pack(side='left', fill='both', expand=True)
        self._scroll_shown = False

        self.body = tk.Frame(self._canvas, bg=BG)
        self._canvas_win = self._canvas.create_window((0, 0), window=self.body, anchor='nw')
        self.body.bind('<Configure>', self._sync_scroll)
        self._canvas.bind('<Configure>', self._on_canvas_resize)

        self.empty = tk.Label(self.body, text='', fg=DIM_FG, bg=BG, font=('Segoe UI', pt10))

        # Fixed bottom card: top programs using disk (global approx. I/O)
        self._build_processes_card(window)

        self._keys = None
        if self.top_processes is not None:
            self.top_processes.set_active(self, True)

        self.refresh()
        window.update_idletasks()
        work = self.work_area() or (0, 0, self.master.winfo_screenwidth(), self.master.winfo_screenheight())
        work_w = max(480, work[2] - work[0])
        work_h = max(360, work[3] - work[1])
        req_w = min(int(work_w * 0.92), max(self._px(580), self.body.winfo_reqwidth() + 44))
        body_h = self.body.winfo_reqheight()
        chrome_h = top_bar.winfo_reqheight() + self._proc_card.winfo_reqheight() + 34
        max_h = int(work_h * 0.84)
        win_h = min(max_h, max(280, body_h + chrome_h))
        window.minsize(560, 280)
        window.geometry(centered_geometry(work, req_w, win_h))
        window.update_idletasks()
        self._sync_scroll()
        bring_window_to_front(window)
        self._schedule_raise()

    def _build_processes_card(self, parent):
        pt8, pt9 = self._pt(8), self._pt(9)
        outer = tk.Frame(parent, bg=BG)
        outer.pack(fill='x', padx=14, pady=(4, 10))
        self._proc_card = outer
        card = tk.Frame(outer, bg=CARD_BG, padx=12, pady=8,
                        highlightthickness=1, highlightbackground=CARD_BORDER)
        card.pack(fill='x')

        hdr = tk.Frame(card, bg=CARD_BG)
        hdr.pack(fill='x')
        self._proc_title_lbl = tk.Label(hdr, text='Programas usando disco agora', fg=FG, bg=CARD_BG,
                                        font=('Segoe UI', pt9, 'bold'))
        self._proc_title_lbl.pack(side='left')
        self._proc_sub_lbl = tk.Label(hdr, text='(E/S global aprox.)', fg=DIM_FG, bg=CARD_BG,
                                      font=('Segoe UI', pt8))
        self._proc_sub_lbl.pack(side='left', padx=(6, 0))
        self.resmon_btn = _action_button(hdr, 'Monitor de Recursos', self.open_resmon, font_pt=pt8)
        self.resmon_btn.pack(side='right')

        tk.Frame(card, bg=CARD_BORDER, height=1).pack(fill='x', pady=(6, 4))

        list_host = tk.Frame(card, bg=CARD_BG)
        list_host.pack(fill='x')
        self._proc_empty = tk.Label(list_host, text='Coletando…', fg=DIM_FG, bg=CARD_BG,
                                    font=('Segoe UI', pt8), anchor='w')
        self._proc_empty.pack(fill='x')

        self.proc_rows = []
        for _ in range(PROC_SLOTS):
            row = tk.Frame(list_host, bg=CARD_BG)
            name = tk.Label(row, text='', fg=FG, bg=CARD_BG, font=('Segoe UI', pt9), anchor='w', width=26)
            name.pack(side='left', fill='x', expand=True)
            ra = tk.Label(row, text='↓', fg=READ_ARROW, bg=CARD_BG, font=('Segoe UI', pt8, 'bold'))
            ra.pack(side='left', padx=(8, 2))
            read_lbl = tk.Label(row, text='', fg=FG, bg=CARD_BG, font=('Segoe UI', pt8), width=10, anchor='w')
            read_lbl.pack(side='left')
            wa = tk.Label(row, text='↑', fg=WRITE_ARROW, bg=CARD_BG, font=('Segoe UI', pt8, 'bold'))
            wa.pack(side='left', padx=(8, 2))
            write_lbl = tk.Label(row, text='', fg=FG, bg=CARD_BG, font=('Segoe UI', pt8), width=10, anchor='w')
            write_lbl.pack(side='left')
            self.proc_rows.append({'frame': row, 'name': name, 'read_arrow': ra, 'read': read_lbl,
                                   'write_arrow': wa, 'write': write_lbl})

    def _on_canvas_resize(self, event):
        if self._canvas is not None and self._canvas_win is not None:
            self._canvas.itemconfigure(self._canvas_win, width=event.width)
            self._sync_scroll()

    def _sync_scroll(self, event=None):
        if self._canvas is None or self.body is None:
            return
        try:
            self._canvas.configure(scrollregion=self._canvas.bbox('all'))
            content_h = self.body.winfo_reqheight()
            view_h = self._canvas.winfo_height()
            needs = view_h > 1 and content_h > view_h
            if needs and not self._scroll_shown:
                self._scrollbar.pack(side='right', fill='y', padx=(4, 0))
                self._scroll_shown = True
            elif not needs and self._scroll_shown:
                self._scrollbar.pack_forget()
                self._canvas.yview_moveto(0.0)
                self._scroll_shown = False
        except tk.TclError:
            pass

    def _on_mousewheel(self, event):
        if self._canvas is None or not self._scroll_shown:
            return
        step = -1 if event.delta > 0 else 1
        self._canvas.yview_scroll(step, 'units')

    def close(self):
        self._cancel_all_scans()
        if self.top_processes is not None:
            try:
                self.top_processes.set_active(self, False)
            except Exception:
                pass
        window, self.window = self.window, None
        after_id, self._after_id = self._after_id, None
        raise_id, self._raise_id = self._raise_id, None
        poll_id, self._scan_poll_id = self._scan_poll_id, None
        self.blocks, self._keys, self.body, self.empty = [], None, None, None
        self.proc_rows, self._proc_empty, self.resmon_btn = [], None, None
        self.summary_label, self._canvas, self._canvas_win, self._scrollbar = None, None, None, None
        self._scroll_shown = False
        self._folder_results.clear()
        if window is None:
            return
        try:
            if raise_id is not None:
                window.after_cancel(raise_id)
            if after_id is not None:
                window.after_cancel(after_id)
            if poll_id is not None:
                window.after_cancel(poll_id)
            window.destroy()
        except tk.TclError:
            pass  # Tk is already gone while the program closes.

    def refresh(self):
        if self.window is None:
            return
        if self._after_id is not None:
            try:
                self.window.after_cancel(self._after_id)
            except tk.TclError:
                pass
        prefs = self.prefs()
        if self._scale() != self._last_scale:
            self.apply_scale()
            return
        view = disk_view(self.monitor.snapshot(), prefs, FG)
        if self.summary_label is not None:
            summary_text, summary_color = disk_summary(view, prefs['colors'], DIM_FG)
            self.summary_label.config(text=summary_text, fg=summary_color)
        keys = [disk['key'] for disk in view]
        if keys != self._keys:
            self._rebuild(view)
            self._keys = keys
        for block, disk in zip(self.blocks, view):
            self._fill(block, disk)
        self._drain_scan_results()
        self._fill_processes()
        self._sync_scroll()
        self._after_id = self.window.after(REFRESH_MS, self.refresh)

    def _fill_processes(self):
        if self._proc_empty is None:
            return
        if self.top_processes is None:
            self._proc_empty.config(text='Coleta de processos indisponível')
            self._proc_empty.pack(fill='x')
            for row in self.proc_rows:
                row['frame'].pack_forget()
            return
        snap = self.top_processes.snapshot()
        if snap is None:
            self._proc_empty.config(text='Coletando…')
            self._proc_empty.pack(fill='x')
            for row in self.proc_rows:
                row['frame'].pack_forget()
            return
        entries = getattr(snap, 'io_detail', ()) or ()
        if not entries:
            self._proc_empty.config(text='Sem atividade relevante de E/S no momento')
            self._proc_empty.pack(fill='x')
            for row in self.proc_rows:
                row['frame'].pack_forget()
            return
        self._proc_empty.pack_forget()
        for idx, row in enumerate(self.proc_rows):
            if idx < len(entries):
                entry = entries[idx]
                row['name'].config(text=entry.name)
                row['read'].config(text=fmt_rate(entry.read))
                row['write'].config(text=fmt_rate(entry.write))
                row['frame'].pack(fill='x', pady=(0 if idx == 0 else 2, 0))
            else:
                row['frame'].pack_forget()

    def _start_folder_scan(self, letter, row_widgets):
        valid = validate_drive_letter(letter)
        if valid is None:
            return
        prev = self._scan_cancels.get(valid)
        if prev is not None:
            prev.set()
        cancel = threading.Event()
        self._scan_cancels[valid] = cancel
        self._folder_scanning.add(valid)
        self._folder_results.pop(valid, None)
        with self._scan_lock:
            self._scan_done.pop(valid, None)
        self._render_folders_panel(valid, row_widgets)

        def worker():
            entries, partial = self.scan_folders(f'{valid}:\\', limit=FOLDER_SLOTS, cancel=cancel)
            if cancel.is_set():
                return
            with self._scan_lock:
                self._scan_done[valid] = (entries, partial, cancel)

        threading.Thread(target=worker, daemon=True, name=f'DiskScan-{valid}').start()
        self._schedule_scan_poll()

    def _schedule_scan_poll(self):
        if self.window is None or self._scan_poll_id is not None:
            return
        try:
            self._scan_poll_id = self.window.after(150, self._poll_scans)
        except tk.TclError:
            pass

    def _poll_scans(self):
        self._scan_poll_id = None
        self._drain_scan_results()
        if self._folder_scanning and self.window is not None:
            self._schedule_scan_poll()

    def _drain_scan_results(self):
        with self._scan_lock:
            ready = list(self._scan_done.items())
            self._scan_done.clear()
        if not ready:
            return
        for letter, (entries, partial, cancel) in ready:
            if self._scan_cancels.get(letter) is not cancel:
                continue
            self._folder_scanning.discard(letter)
            self._folder_results[letter] = (entries, partial)
            for block in self.blocks:
                for row in block['volumes']:
                    if row['letter'] == letter:
                        self._render_folders_panel(letter, row)
        self._sync_scroll()

    def _close_folders_panel(self, letter, row_widgets):
        prev = self._scan_cancels.pop(letter, None)
        if prev is not None:
            prev.set()
        self._folder_scanning.discard(letter)
        self._folder_results.pop(letter, None)
        row_widgets['folders_frame'].pack_forget()
        self._sync_scroll()

    def _render_folders_panel(self, letter, row_widgets):
        frame = row_widgets['folders_frame']
        status = row_widgets['folders_status']
        items = row_widgets['folder_items']
        if letter in self._folder_scanning:
            status.config(text=f'Analisando {letter}:\\…', fg=DIM_FG)
            for item in items:
                item['frame'].pack_forget()
            frame.pack(fill='x', pady=(4, 0))
            return
        result = self._folder_results.get(letter)
        if result is None:
            frame.pack_forget()
            return
        entries, partial = result
        if not entries:
            status.config(text=f'Nenhuma pasta acessível encontrada em {letter}:\\', fg=DIM_FG)
        elif partial:
            status.config(text=f'Maiores pastas em {letter}:\\ (parcial pelo limite de tempo — clique para abrir)', fg=DIM_FG)
        else:
            status.config(text=f'Maiores pastas em {letter}:\\ (clique para abrir no Explorer)', fg=DIM_FG)
        for idx, item in enumerate(items):
            if idx < len(entries):
                path, size = entries[idx]
                item['path'].config(text=path)
                item['size'].config(text=fmt_size(size))
                item['open_cmd'][0] = path
                item['frame'].pack(fill='x', pady=(1, 0))
            else:
                item['frame'].pack_forget()
        frame.pack(fill='x', pady=(4, 0))

    def _rebuild(self, view):
        for child in self.body.winfo_children():
            if child is not self.empty:
                child.destroy()
        self.blocks = []
        if not view:
            self.empty.config(text='Nenhum disco encontrado')
            self.empty.pack(anchor='w')
            return
        self.empty.pack_forget()
        pt8, pt9, pt10 = self._pt(8), self._pt(9), self._pt(10)
        bar_w, bar_h = self._px(BAR_WIDTH), self._px(BAR_HEIGHT)
        act_w, act_h = self._px(ACT_BAR_WIDTH), self._px(ACT_BAR_HEIGHT)
        for index, disk in enumerate(view):
            card = tk.Frame(self.body, bg=CARD_BG, padx=12, pady=9,
                            highlightthickness=1, highlightbackground=CARD_BORDER)
            card.pack(fill='x', anchor='w', pady=(0 if index == 0 else 8, 0))

            header = tk.Frame(card, bg=CARD_BG)
            header.pack(fill='x')
            title = tk.Label(header, fg=FG, bg=CARD_BG, font=('Segoe UI', pt10, 'bold'), anchor='w')
            title.pack(side='left', fill='x', expand=True)
            temp = tk.Label(header, text='', fg=DIM_FG, bg=CARD_BG, font=('Segoe UI', pt9, 'bold'), anchor='e')
            temp.pack(side='right')

            metrics = tk.Frame(card, bg=CARD_BG)
            metrics.pack(fill='x', pady=(6, 0))
            tk.Label(metrics, text='Uso', fg=DIM_FG, bg=CARD_BG, font=('Segoe UI', pt9)).pack(side='left')
            activity_bar = tk.Canvas(metrics, width=act_w, height=act_h,
                                     bg=TROUGH, highlightthickness=0)
            activity_bar.pack(side='left', padx=(6, 6))
            activity = tk.Label(metrics, bg=CARD_BG, font=('Segoe UI', pt9, 'bold'), width=4, anchor='e')
            activity.pack(side='left')

            tk.Frame(metrics, bg=CARD_BORDER, width=1, height=self._px(14)).pack(side='left', padx=10)
            tk.Label(metrics, text='↓', fg=READ_ARROW, bg=CARD_BG, font=('Segoe UI', pt9, 'bold')).pack(side='left')
            tk.Label(metrics, text='Leitura', fg=DIM_FG, bg=CARD_BG, font=('Segoe UI', pt9)).pack(side='left', padx=(2, 5))
            read_rate = tk.Label(metrics, fg=FG, bg=CARD_BG, font=('Segoe UI', pt9), width=10, anchor='w')
            read_rate.pack(side='left')

            tk.Frame(metrics, bg=CARD_BORDER, width=1, height=self._px(14)).pack(side='left', padx=10)
            tk.Label(metrics, text='↑', fg=WRITE_ARROW, bg=CARD_BG, font=('Segoe UI', pt9, 'bold')).pack(side='left')
            tk.Label(metrics, text='Escrita', fg=DIM_FG, bg=CARD_BG, font=('Segoe UI', pt9)).pack(side='left', padx=(2, 5))
            write_rate = tk.Label(metrics, fg=FG, bg=CARD_BG, font=('Segoe UI', pt9), width=10, anchor='w')
            write_rate.pack(side='left')

            tk.Frame(card, bg=CARD_BORDER, height=1).pack(fill='x', pady=(8, 6))

            rows = []
            for vol_index, volume in enumerate(disk['volumes']):
                letter = volume['letter']
                vol_box = tk.Frame(card, bg=CARD_BG)
                vol_box.pack(fill='x', pady=(0 if vol_index == 0 else 6, 0))

                row = tk.Frame(vol_box, bg=CARD_BG)
                row.pack(fill='x')
                name = tk.Label(row, fg=FG, bg=CARD_BG, font=('Segoe UI', pt9), anchor='w', width=14, cursor='hand2')
                name.pack(side='left')
                bar = tk.Canvas(row, width=bar_w, height=bar_h, bg=TROUGH, highlightthickness=0,
                                cursor='hand2')
                bar.pack(side='left', padx=(0, 6))
                percent = tk.Label(row, fg=FG, bg=CARD_BG, font=('Segoe UI', pt9, 'bold'), width=4, anchor='e',
                                   cursor='hand2')
                percent.pack(side='left', padx=(0, 8))
                space = tk.Label(row, fg=FG, bg=CARD_BG, font=('Segoe UI', pt9), anchor='w', width=17, cursor='hand2')
                space.pack(side='left')
                free = tk.Label(row, fg=DIM_FG, bg=CARD_BG, font=('Segoe UI', pt9), anchor='w', width=12, cursor='hand2')
                free.pack(side='left', padx=(4, 4))
                open_btn = _action_button(row, 'Abrir', lambda l=letter: self.open_volume(l), font_pt=pt8)
                open_btn.pack(side='right')
                for widget in (row, name, bar, percent, space, free):
                    widget.bind('<Double-Button-1>', lambda event, l=letter: self.open_volume(l))

                # Recommendation banner (packed only when warning/high)
                rec_frame = tk.Frame(vol_box, bg=REC_BG, padx=8, pady=5,
                                     highlightthickness=1, highlightbackground=CARD_BORDER)
                rec_stripe = tk.Frame(rec_frame, bg=CARD_BORDER, width=3)
                rec_stripe.pack(side='left', fill='y', padx=(0, 8))
                rec_inner = tk.Frame(rec_frame, bg=REC_BG)
                rec_inner.pack(side='left', fill='x', expand=True)
                rec_label = tk.Label(rec_inner, text='', fg=FG, bg=REC_BG, font=('Segoe UI', pt8, 'bold'), anchor='w')
                rec_label.pack(fill='x')
                rec_btns = tk.Frame(rec_inner, bg=REC_BG)
                rec_btns.pack(fill='x', pady=(4, 0))
                cleanup_btn = _action_button(rec_btns, 'Limpeza de disco',
                                             lambda l=letter: self.open_cleanup(l), font_pt=pt8)
                cleanup_btn.pack(side='left', padx=(0, 6))

                row_dict = {}
                scan_btn = _action_button(rec_btns, 'Maiores pastas',
                                          lambda l=letter, rd=row_dict: self._start_folder_scan(l, rd), font_pt=pt8)
                scan_btn.pack(side='left', padx=(0, 6))
                storage_btn = None
                if letter == 'C':
                    storage_btn = _action_button(rec_btns, 'Armazenamento', self.open_storage, font_pt=pt8)
                    storage_btn.pack(side='left', padx=(0, 6))

                # On-demand largest folders panel (packed only when scanning/has results)
                folders_frame = tk.Frame(vol_box, bg=REC_BG, padx=8, pady=5,
                                         highlightthickness=1, highlightbackground=CARD_BORDER)
                f_hdr = tk.Frame(folders_frame, bg=REC_BG)
                f_hdr.pack(fill='x')
                folders_status = tk.Label(f_hdr, text='', fg=DIM_FG, bg=REC_BG, font=('Segoe UI', pt8), anchor='w')
                folders_status.pack(side='left', fill='x', expand=True)
                _action_button(f_hdr, '✕', lambda l=letter, rd=row_dict: self._close_folders_panel(l, rd),
                               font_pt=pt8).pack(side='right')
                folder_items = []
                for _ in range(FOLDER_SLOTS):
                    f_row = tk.Frame(folders_frame, bg=REC_BG, cursor='hand2')
                    path_lbl = tk.Label(f_row, text='', fg=FG, bg=REC_BG, font=('Segoe UI', pt8), anchor='w', cursor='hand2')
                    path_lbl.pack(side='left', fill='x', expand=True)
                    size_lbl = tk.Label(f_row, text='', fg=DIM_FG, bg=REC_BG, font=('Segoe UI', pt8), anchor='e', width=10, cursor='hand2')
                    size_lbl.pack(side='right')
                    open_cmd = ['']
                    for w in (f_row, path_lbl, size_lbl):
                        w.bind('<Button-1>', lambda event, oc=open_cmd: self.open_folder(oc[0]))
                    folder_items.append({'frame': f_row, 'path': path_lbl, 'size': size_lbl, 'open_cmd': open_cmd})

                row_dict.update({
                    'letter': letter, 'name': name, 'bar': bar, 'bar_w': bar_w, 'bar_h': bar_h,
                    'percent': percent, 'space': space, 'free': free,
                    'open_btn': open_btn, 'rec_frame': rec_frame, 'rec_stripe': rec_stripe, 'rec_label': rec_label,
                    'cleanup_btn': cleanup_btn, 'scan_btn': scan_btn, 'storage_btn': storage_btn,
                    'folders_frame': folders_frame, 'folders_status': folders_status, 'folder_items': folder_items,
                })
                rows.append(row_dict)
            self.blocks.append({
                'title': title,
                'temp': temp,
                'activity': activity,
                'activity_bar': activity_bar,
                'act_w': act_w,
                'act_h': act_h,
                'read_rate': read_rate,
                'write_rate': write_rate,
                'volumes': rows,
            })

    def _fill(self, block, disk):
        block['title'].config(text=disk['title'])
        block['temp'].config(text=disk['temp_text'], fg=disk['temp_color'])
        block['activity'].config(text=disk['activity'], fg=disk['activity_color'])
        act_bar = block['activity_bar']
        act_bar.delete('all')
        if disk['activity_fraction'] is not None:
            fill_w = int(block['act_w'] * disk['activity_fraction'])
            if fill_w > 0:
                bar_color = IDLE_BAR if disk['activity_color'] == FG else disk['activity_color']
                act_bar.create_rectangle(0, 0, fill_w, block['act_h'], fill=bar_color, width=0)
        block['read_rate'].config(text=disk['read_rate'])
        block['write_rate'].config(text=disk['write_rate'])
        for row, volume in zip(block['volumes'], disk['volumes']):
            row['name'].config(text=volume['name'])
            row['percent'].config(text=volume['percent_text'],
                                  fg=volume['bar_color'] if volume['space_level'] != 'none' else FG)
            row['space'].config(text=volume['space'])
            row['free'].config(text=volume['free'])
            bar = row['bar']
            bar.delete('all')
            if volume['fraction'] is not None:
                bar.create_rectangle(0, 0, int(row['bar_w'] * volume['fraction']), row['bar_h'],
                                     fill=volume['bar_color'], width=0)
            if volume['space_level'] != 'none':
                row['rec_stripe'].config(bg=volume['bar_color'])
                row['rec_label'].config(text='⚠ ' + volume['recommendation'], fg=volume['bar_color'])
                if not row['rec_frame'].winfo_manager():
                    row['rec_frame'].pack(fill='x', pady=(5, 0))
            elif row['rec_frame'].winfo_manager():
                row['rec_frame'].pack_forget()
            self._render_folders_panel(volume['letter'], row)
