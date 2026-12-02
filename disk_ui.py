"""The disks window: one block per physical disk, a row per volume. Draws disk_view() only."""
import os
import tkinter as tk

from disk_monitor import disk_view
from traffic_history_ui import BG, FG, bring_window_to_front, centered_geometry, pointer_work_area

REFRESH_MS = 1000
BAR_WIDTH, BAR_HEIGHT = 160, 10
ACT_BAR_WIDTH, ACT_BAR_HEIGHT = 84, 8
CARD_BG = '#1e2126'
CARD_BORDER = '#2c3038'
TROUGH = '#33373d'
IDLE_BAR = '#5a6573'
READ_ARROW = '#5fb0ff'
WRITE_ARROW = '#ff9d5f'
DIM_FG = '#8a8f96'


def _open_in_explorer(letter):
    os.startfile(f'{letter}:\\')


class DiskWindow:
    title = 'SysMonitor · Discos'

    def __init__(self, master, monitor, prefs, open_volume=None, work_area=None):
        self.master = master
        self.monitor = monitor
        self.prefs = prefs
        self.open_volume = open_volume or _open_in_explorer
        self.work_area = work_area or pointer_work_area
        self.window = None
        self.body = None
        self.empty = None
        self.blocks = []
        self._keys = None
        self._after_id = None
        self._raise_id = None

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
        self.body = tk.Frame(window, bg=BG, padx=14, pady=10)
        self.body.pack(fill='both', expand=True)
        self.empty = tk.Label(self.body, text='', fg=DIM_FG, bg=BG, font=('Segoe UI', 10))
        self._keys = None
        self.refresh()
        window.update_idletasks()
        work = self.work_area() or (0, 0, self.master.winfo_screenwidth(), self.master.winfo_screenheight())
        window.geometry(centered_geometry(work, max(460, window.winfo_reqwidth()), window.winfo_reqheight()))
        bring_window_to_front(window)
        self._schedule_raise()

    def close(self):
        window, self.window = self.window, None
        after_id, self._after_id = self._after_id, None
        raise_id, self._raise_id = self._raise_id, None
        self.blocks, self._keys, self.body, self.empty = [], None, None, None
        if window is None:
            return
        try:
            if raise_id is not None:
                window.after_cancel(raise_id)
            if after_id is not None:
                window.after_cancel(after_id)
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
        view = disk_view(self.monitor.snapshot(), self.prefs(), FG)
        keys = [disk['key'] for disk in view]
        if keys != self._keys:
            self._rebuild(view)
            self._keys = keys
        for block, disk in zip(self.blocks, view):
            self._fill(block, disk)
        self._after_id = self.window.after(REFRESH_MS, self.refresh)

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
        for index, disk in enumerate(view):
            card = tk.Frame(self.body, bg=CARD_BG, padx=12, pady=9,
                            highlightthickness=1, highlightbackground=CARD_BORDER)
            card.pack(fill='x', anchor='w', pady=(0 if index == 0 else 8, 0))
            title = tk.Label(card, fg=FG, bg=CARD_BG, font=('Segoe UI', 10, 'bold'), anchor='w')
            title.pack(fill='x')

            metrics = tk.Frame(card, bg=CARD_BG)
            metrics.pack(fill='x', pady=(6, 0))
            tk.Label(metrics, text='Uso', fg=DIM_FG, bg=CARD_BG, font=('Segoe UI', 9)).pack(side='left')
            activity_bar = tk.Canvas(metrics, width=ACT_BAR_WIDTH, height=ACT_BAR_HEIGHT,
                                     bg=TROUGH, highlightthickness=0)
            activity_bar.pack(side='left', padx=(6, 6))
            activity = tk.Label(metrics, bg=CARD_BG, font=('Segoe UI', 9, 'bold'), width=4, anchor='e')
            activity.pack(side='left')

            tk.Frame(metrics, bg=CARD_BORDER, width=1, height=14).pack(side='left', padx=10)
            tk.Label(metrics, text='↓', fg=READ_ARROW, bg=CARD_BG, font=('Segoe UI', 9, 'bold')).pack(side='left')
            tk.Label(metrics, text='Leitura', fg=DIM_FG, bg=CARD_BG, font=('Segoe UI', 9)).pack(side='left', padx=(2, 5))
            read_rate = tk.Label(metrics, fg=FG, bg=CARD_BG, font=('Segoe UI', 9), width=10, anchor='w')
            read_rate.pack(side='left')

            tk.Frame(metrics, bg=CARD_BORDER, width=1, height=14).pack(side='left', padx=10)
            tk.Label(metrics, text='↑', fg=WRITE_ARROW, bg=CARD_BG, font=('Segoe UI', 9, 'bold')).pack(side='left')
            tk.Label(metrics, text='Escrita', fg=DIM_FG, bg=CARD_BG, font=('Segoe UI', 9)).pack(side='left', padx=(2, 5))
            write_rate = tk.Label(metrics, fg=FG, bg=CARD_BG, font=('Segoe UI', 9), width=10, anchor='w')
            write_rate.pack(side='left')

            tk.Frame(card, bg=CARD_BORDER, height=1).pack(fill='x', pady=(8, 6))

            rows = []
            for vol_index, volume in enumerate(disk['volumes']):
                row = tk.Frame(card, bg=CARD_BG)
                row.pack(fill='x', pady=(0 if vol_index == 0 else 4, 0))
                name = tk.Label(row, fg=FG, bg=CARD_BG, font=('Segoe UI', 9), anchor='w', width=14, cursor='hand2')
                name.pack(side='left')
                bar = tk.Canvas(row, width=BAR_WIDTH, height=BAR_HEIGHT, bg=TROUGH, highlightthickness=0,
                                cursor='hand2')
                bar.pack(side='left', padx=(0, 10))
                space = tk.Label(row, fg=FG, bg=CARD_BG, font=('Segoe UI', 9), anchor='w', width=17, cursor='hand2')
                space.pack(side='left')
                free = tk.Label(row, fg=DIM_FG, bg=CARD_BG, font=('Segoe UI', 9), anchor='w', cursor='hand2')
                free.pack(side='left', padx=(8, 0))
                for widget in (row, name, bar, space, free):
                    widget.bind('<Double-Button-1>',
                                lambda event, letter=volume['letter']: self.open_volume(letter))
                rows.append({'name': name, 'bar': bar, 'space': space, 'free': free})
            self.blocks.append({
                'title': title,
                'activity': activity,
                'activity_bar': activity_bar,
                'read_rate': read_rate,
                'write_rate': write_rate,
                'volumes': rows,
            })

    @staticmethod
    def _fill(block, disk):
        block['title'].config(text=disk['title'])
        block['activity'].config(text=disk['activity'], fg=disk['activity_color'])
        act_bar = block['activity_bar']
        act_bar.delete('all')
        if disk['activity_fraction'] is not None:
            fill_w = int(ACT_BAR_WIDTH * disk['activity_fraction'])
            if fill_w > 0:
                bar_color = IDLE_BAR if disk['activity_color'] == FG else disk['activity_color']
                act_bar.create_rectangle(0, 0, fill_w, ACT_BAR_HEIGHT, fill=bar_color, width=0)
        block['read_rate'].config(text=disk['read_rate'])
        block['write_rate'].config(text=disk['write_rate'])
        for row, volume in zip(block['volumes'], disk['volumes']):
            row['name'].config(text=volume['name'])
            row['space'].config(text=volume['space'])
            row['free'].config(text=volume['free'])
            bar = row['bar']
            bar.delete('all')
            if volume['fraction'] is not None:
                bar.create_rectangle(0, 0, int(BAR_WIDTH * volume['fraction']), BAR_HEIGHT,
                                     fill=volume['bar_color'], width=0)
