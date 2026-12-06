"""One text & icon size editor per hidden Tk root, with live preview across widget and detail windows."""
import configparser
import tkinter as tk
from tkinter import ttk

from traffic_history_ui import centered_geometry, pointer_work_area
from ui_scale import (DEFAULT_DETAILS_SCALE, DEFAULT_FONT_SIZE, DEFAULT_ICON_SIZE,
                      DETAILS_SCALE_STEP, MAX_DETAILS_SCALE, MAX_FONT_SIZE, MAX_ICON_SIZE,
                      MIN_DETAILS_SCALE, MIN_FONT_SIZE, MIN_ICON_SIZE,
                      apply_text_sizes_to_cfg, clamp_details_scale, clamp_font_size,
                      clamp_icon_size, load_text_sizes, save_text_sizes, scaled_pt)


def open_text_size_editor(master, cfg, path, on_preview=None, on_saved=None, work_area=None):
    editor = getattr(master, '_text_size_editor', None)
    if editor is not None and editor.window.winfo_exists():
        editor.window.deiconify()
        editor.window.lift()
        editor.window.focus_force()
        return editor
    editor = TextSizeEditor(master, cfg, path, on_preview=on_preview, on_saved=on_saved,
                            work_area=work_area)
    master._text_size_editor = editor
    return editor


class TextSizeEditor:
    def __init__(self, master, cfg, path, on_preview=None, on_saved=None, work_area=None):
        self.master = master
        self.cfg = cfg
        self.path = path
        self.on_preview = on_preview
        self.on_saved = on_saved
        self.work_area = work_area or pointer_work_area
        self._original = load_text_sizes(cfg)
        self._values = dict(self._original)
        self._saved = False

        self.window = tk.Toplevel(master)
        self.window.withdraw()
        self.window.title('Tamanho do texto e ícones — SysMonitor')
        self.window.resizable(False, False)
        self.window.attributes('-topmost', True)
        self.window.protocol('WM_DELETE_WINDOW', self.cancel)

        frame = ttk.Frame(self.window, padding=16)
        frame.pack(fill='both', expand=True)

        ttk.Label(
            frame,
            text='Ajuste os tamanhos abaixo. As mudanças aparecem na tela\nem tempo real para você conferir a leitura antes de salvar:',
            justify='left',
        ).pack(anchor='w', pady=(0, 12))

        grid = ttk.Frame(frame)
        grid.pack(fill='x')

        self._value_labels = {}
        self._minus_btns = {}
        self._plus_btns = {}

        self._add_stepper(grid, 0, 'font_size', 'Texto na barra (widget):',
                          lambda: self.step_font(-1), lambda: self.step_font(1))
        self._add_stepper(grid, 1, 'icon_size', 'Ícones na barra (disco / alerta):',
                          lambda: self.step_icon(-1), lambda: self.step_icon(1))

        self.link_var = tk.BooleanVar(master=self.window,
                                      value=(self._values['icon_size'] == self._values['font_size']))
        ttk.Checkbutton(
            grid,
            text='Vincular tamanho dos ícones ao texto na barra',
            variable=self.link_var,
            command=self._on_link_toggle,
        ).grid(row=2, column=0, columnspan=4, sticky='w', pady=(4, 10))

        self._add_stepper(grid, 3, 'details_scale', 'Janelas de detalhes (Discos, Gráficos):',
                          lambda: self.step_details(-DETAILS_SCALE_STEP),
                          lambda: self.step_details(DETAILS_SCALE_STEP))

        # Live sample preview box inside the dialog
        preview_box = tk.Frame(frame, bg='#1e2126', padx=10, pady=8,
                               highlightthickness=1, highlightbackground='#33373d')
        preview_box.pack(fill='x', pady=(12, 6))
        self._preview_bar_row = tk.Frame(preview_box, bg='#1e2126')
        self._preview_bar_row.pack(anchor='w')
        self._preview_bar_lbl = tk.Label(self._preview_bar_row,
                                         text='Barra:  ↓ 42,5 Mbps   CPU 35% 58°   MEM 48%  ',
                                         fg='#e6e6e6', bg='#1e2126')
        self._preview_bar_lbl.pack(side='left')
        self._preview_icon_lbl = tk.Label(self._preview_bar_row, text='⚠',
                                          fg='#ff9d5f', bg='#1e2126')
        self._preview_icon_lbl.pack(side='left')

        self._preview_details_lbl = tk.Label(
            preview_box,
            text='Janelas:  Disco 0 · 45°C · ↓ 48,2 MB/s · 83% usado',
            fg='#b8bec7', bg='#1e2126', anchor='w',
        )
        self._preview_details_lbl.pack(anchor='w', pady=(4, 0))

        self.error = ttk.Label(frame, text='', foreground='#b00020', wraplength=380)
        self.error.pack(anchor='w', pady=(2, 0))

        buttons = ttk.Frame(frame)
        buttons.pack(fill='x', pady=(10, 0))
        ttk.Button(buttons, text='Restaurar padrão', command=self.restore_defaults).pack(side='left', padx=(0, 18))
        ttk.Button(buttons, text='Salvar', command=self.save).pack(side='left', padx=4)
        ttk.Button(buttons, text='Cancelar', command=self.cancel).pack(side='left')

        self.window.bind('<Return>', lambda event: self.save())
        self.window.bind('<Escape>', lambda event: self.cancel())

        self._refresh_controls()
        self.window.update_idletasks()
        w, h = max(480, self.window.winfo_reqwidth()), self.window.winfo_reqheight()
        work = self.work_area() or (0, 0, self.window.winfo_screenwidth(), self.window.winfo_screenheight())
        self.window.geometry(centered_geometry(work, w, h))
        self.window.deiconify()
        self.window.lift()
        self.window.focus_force()

    def _add_stepper(self, parent, row, key, label, dec_cmd, inc_cmd):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky='w', pady=4, padx=(0, 14))
        minus = ttk.Button(parent, text='−', width=3, command=dec_cmd)
        minus.grid(row=row, column=1, padx=2, pady=4)
        val_lbl = ttk.Label(parent, text='', width=7, anchor='center')
        val_lbl.grid(row=row, column=2, padx=4, pady=4)
        plus = ttk.Button(parent, text='+', width=3, command=inc_cmd)
        plus.grid(row=row, column=3, padx=2, pady=4)
        self._value_labels[key] = val_lbl
        self._minus_btns[key] = minus
        self._plus_btns[key] = plus

    def _on_link_toggle(self):
        if self.link_var.get():
            self._values['icon_size'] = clamp_icon_size(self._values['font_size'])
            self._emit_preview()

    def step_font(self, delta):
        new_font = clamp_font_size(self._values['font_size'] + delta)
        self._values['font_size'] = new_font
        if self.link_var.get():
            self._values['icon_size'] = clamp_icon_size(new_font)
        self._emit_preview()

    def step_icon(self, delta):
        new_icon = clamp_icon_size(self._values['icon_size'] + delta)
        self._values['icon_size'] = new_icon
        if new_icon != self._values['font_size']:
            self.link_var.set(False)
        self._emit_preview()

    def step_details(self, delta):
        self._values['details_scale'] = clamp_details_scale(self._values['details_scale'] + delta)
        self._emit_preview()

    def restore_defaults(self):
        self._values = {
            'font_size': DEFAULT_FONT_SIZE,
            'icon_size': DEFAULT_ICON_SIZE,
            'details_scale': DEFAULT_DETAILS_SCALE,
        }
        self.link_var.set(True)
        self.error.configure(text='')
        self._emit_preview()

    def _refresh_controls(self):
        fs = self._values['font_size']
        ics = self._values['icon_size']
        ds = self._values['details_scale']
        self._value_labels['font_size'].configure(text=f'{fs} pt')
        self._value_labels['icon_size'].configure(text=f'{ics} pt')
        self._value_labels['details_scale'].configure(text=f'{ds}%')
        self._minus_btns['font_size'].configure(state='normal' if fs > MIN_FONT_SIZE else 'disabled')
        self._plus_btns['font_size'].configure(state='normal' if fs < MAX_FONT_SIZE else 'disabled')
        self._minus_btns['icon_size'].configure(state='normal' if ics > MIN_ICON_SIZE else 'disabled')
        self._plus_btns['icon_size'].configure(state='normal' if ics < MAX_ICON_SIZE else 'disabled')
        self._minus_btns['details_scale'].configure(state='normal' if ds > MIN_DETAILS_SCALE else 'disabled')
        self._plus_btns['details_scale'].configure(state='normal' if ds < MAX_DETAILS_SCALE else 'disabled')
        self._preview_bar_lbl.configure(font=('Segoe UI', fs))
        self._preview_icon_lbl.configure(font=('Segoe UI', ics))
        self._preview_details_lbl.configure(font=('Segoe UI', scaled_pt(9, ds)))

    def _emit_preview(self):
        self._refresh_controls()
        normalized = apply_text_sizes_to_cfg(self.cfg, self._values)
        if self.on_preview is not None:
            self.on_preview(dict(normalized))

    def save(self):
        try:
            saved = save_text_sizes(self.path, self.cfg, self._values)
        except (ValueError, OSError, configparser.Error) as exc:
            self.error.configure(text=f'Não foi possível salvar: {exc}')
            return
        self._saved = True
        if self.on_saved is not None:
            self.on_saved(dict(saved))
        self.close()

    def cancel(self):
        if not self._saved:
            restored = apply_text_sizes_to_cfg(self.cfg, self._original)
            if self.on_preview is not None:
                self.on_preview(dict(restored))
        self.close()

    def close(self):
        self.master._text_size_editor = None
        try:
            self.window.destroy()
        except tk.TclError:
            pass
