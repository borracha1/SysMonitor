"""One compact-mode editor per hidden Tk root; shared across all taskbar widgets."""
import configparser
import tkinter as tk
from tkinter import ttk

from compact_mode import DEFAULT_COMPACT, ITEMS, load_compact_mode, save_compact_mode
from traffic_history_ui import centered_geometry, pointer_work_area

ITEM_LABELS = (
    ('net', 'Rede (download e upload)', 0),
    ('net_split', 'Separar IPv4 e IPv6 (quando ativo)', 20),
    ('ping', 'Ping (latência e perda)', 0),
    ('hw', 'CPU e GPU', 0),
    ('mem', 'Memória (MEM)', 0),
    ('disk', 'Discos', 0),
)


def open_compact_editor(master, cfg, path, on_saved=None, work_area=None):
    editor = getattr(master, '_compact_mode_editor', None)
    if editor is not None and editor.window.winfo_exists():
        editor.window.deiconify()
        editor.window.lift()
        editor.window.focus_force()
        return editor
    editor = CompactModeEditor(master, cfg, path, on_saved, work_area=work_area)
    master._compact_mode_editor = editor
    return editor


class CompactModeEditor:
    def __init__(self, master, cfg, path, on_saved=None, work_area=None):
        self.master = master
        self.cfg = cfg
        self.path = path
        self.on_saved = on_saved
        self.work_area = work_area or pointer_work_area
        self.window = tk.Toplevel(master)
        self.window.withdraw()
        self.window.title('Modo compacto — SysMonitor')
        self.window.resizable(False, False)
        self.window.attributes('-topmost', True)
        self.window.protocol('WM_DELETE_WINDOW', self.close)

        frame = ttk.Frame(self.window, padding=16)
        frame.pack(fill='both', expand=True)

        ttk.Label(
            frame,
            text='Escolha o que continua aparecendo na barra\nquando não houver espaço para tudo:',
            justify='left',
        ).pack(anchor='w', pady=(0, 10))

        values = load_compact_mode(cfg)
        self.vars = {}
        self.checks = {}
        for key, title, indent in ITEM_LABELS:
            var = tk.BooleanVar(master=self.window, value=values[key])
            cmd = self._sync_net_split_state if key == 'net' else None
            chk = ttk.Checkbutton(frame, text=title, variable=var, command=cmd)
            chk.pack(anchor='w', padx=(indent, 0), pady=2)
            self.vars[key] = var
            self.checks[key] = chk
        self._sync_net_split_state()

        ttk.Label(
            frame,
            text='Pelo menos um item precisa ficar marcado.\n'
                 'Quando faltar espaço, mostra só os itens marcados.\n'
                 'Se ainda não couber, junta o tráfego em total.',
            foreground='#555555',
            justify='left',
        ).pack(anchor='w', pady=(10, 4))

        self.error = ttk.Label(frame, text='', foreground='#b00020', wraplength=340)
        self.error.pack(anchor='w', pady=(2, 0))

        buttons = ttk.Frame(frame)
        buttons.pack(fill='x', pady=(10, 0))
        ttk.Button(buttons, text='Restaurar padrão', command=self.restore_defaults).pack(side='left', padx=(0, 14))
        ttk.Button(buttons, text='Salvar', command=self.save).pack(side='left', padx=4)
        ttk.Button(buttons, text='Cancelar', command=self.close).pack(side='left')

        self.window.bind('<Return>', lambda event: self.save())
        self.window.bind('<Escape>', lambda event: self.close())

        self.window.update_idletasks()
        w, h = self.window.winfo_reqwidth(), self.window.winfo_reqheight()
        work = self.work_area() or (0, 0, self.window.winfo_screenwidth(), self.window.winfo_screenheight())
        self.window.geometry(centered_geometry(work, w, h))
        self.window.deiconify()
        self.window.lift()
        self.window.focus_force()

    def _sync_net_split_state(self):
        net_on = bool(self.vars['net'].get())
        if not net_on:
            self.vars['net_split'].set(False)
        self.checks['net_split'].configure(state='normal' if net_on else 'disabled')

    def restore_defaults(self):
        for key in ITEMS:
            self.vars[key].set(DEFAULT_COMPACT[key])
        self._sync_net_split_state()
        self.error.configure(text='')

    def save(self):
        values = {key: bool(self.vars[key].get()) for key in ITEMS}
        try:
            saved = save_compact_mode(self.path, self.cfg, values)
        except (ValueError, OSError, configparser.Error) as exc:
            self.error.configure(text=f'Não foi possível salvar: {exc}')
            return
        if self.on_saved is not None:
            self.on_saved(saved)
        self.close()

    def close(self):
        self.master._compact_mode_editor = None
        try:
            self.window.destroy()
        except tk.TclError:
            pass
