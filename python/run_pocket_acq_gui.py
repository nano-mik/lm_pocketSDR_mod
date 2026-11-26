#!/usr/bin/env python3
"""Tkinter GUI for PocketSDR acquisition: batch recordings and JSON presets."""
from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import shlex
import string
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
from tkinter.scrolledtext import ScrolledText

from pocket_acq_batch import discover_recordings, prepare_batch, run_batch

# Make locally installed drag-and-drop support available automatically.
local_gui_lib = Path.home() / '.local/lib/pocket_gui'
if local_gui_lib.is_dir() and str(local_gui_lib) not in sys.path:
    sys.path.insert(0, str(local_gui_lib))

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    ROOT_CLASS = TkinterDnD.Tk
except ImportError:
    DND_FILES = None
    ROOT_CLASS = tk.Tk

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = BASE_DIR / 'run_pocket_acq_gui.json'
# (flag, label, default value, enabled by default, file dialog kind)
ARGUMENTS = (
    ('-sig', 'Signal type', 'L1CA', False, None),
    ('-prn', 'PRN(s)', '1', True, None),
    ('-tint', 'Integration time (ms)', '30', True, None),
    ('-toff', 'Time offset (ms)', '100', True, None),
    ('-f', 'Sampling frequency (MHz)', '16.368', True, None),
    ('-fi', 'Intermediate frequency (MHz)', '4.013', True, None),
    ('-IQ', 'Complex IQ samples', '', True, None),
    ('-d', 'Maximum Doppler (Hz)', '5000', False, None),
    ('-p', 'Power plot', '', False, None),
    ('-l', 'Doppler plot', '', False, None),
    ('-3d', '3D correlation plot', '', False, None),
    ('-nz', 'Disable zero padding', '', False, None),
    ('-np', 'No plots', '', True, None),
    ('-s', 'Short output', '', False, None),
    ('-bg', 'Background flag', '', False, None),
    ('-wm', 'Evaluate Kasami', '', True, None),
    ('-csv', 'CSV output folder (supports {toff}, {tint}, {prn}, {stem}, ...)', '', True, 'directory'),
    ('-sdr', 'SDR type', 'gnuradio', True, None),
    ('-h', 'Show help (exits)', '', False, None),
)
FLAG_ONLY = {'-IQ', '-p', '-l', '-3d', '-nz', '-np', '-s', '-bg', '-wm', '-h'}
DEFAULT_RECORDING = str(Path.home() / 'SDR_Recording/remote')


def csv_for_recording(recording: str, output_folder: str,
                      values: dict | None = None, enabled: dict | None = None) -> Path:
    """Derive a CSV name; resolve optional parameter tags in its parent directory."""
    source = Path(os.path.expanduser(recording)).resolve()
    if output_folder.strip():
        tags = {'stem': source.stem, 'filename': source.name, 'ext': source.suffix.lstrip('.')}
        aliases = {'f': 'freq', 'fi': 'fi', 'sig': 'sig', 'prn': 'prn',
                   'tint': 'tint', 'toff': 'toff', 'd': 'd', 'sdr': 'sdr'}
        for flag, tag in aliases.items():
            key = '-' + flag
            if values is not None and key in values and (enabled is None or enabled.get(key, True)):
                tags[tag] = values[key].strip()
                tags[flag] = values[key].strip()  # {f} and {freq} both work
        for tag, value in tags.items():
            if not value or value in ('.', '..') or '/' in value or '\\' in value:
                raise ValueError(f'Unsafe value for output folder tag {{{tag}}}: {value!r}')
        parts = []
        for literal, name, spec, conversion in string.Formatter().parse(output_folder.strip()):
            parts.append(literal)
            if name is not None:
                if spec or conversion or name not in tags:
                    raise ValueError(f'Unknown or unavailable output folder tag: {{{name}}}')
                parts.append(tags[name])
        folder = Path(os.path.expanduser(''.join(parts)))
        if not folder.is_absolute():
            folder = BASE_DIR / folder
    else:
        folder = source.parent
    return (folder / (source.stem + '.csv')).resolve()


def build_command(script: str, values: dict, enabled: dict, recording: str | None,
                  csv_override=None) -> list[str]:
    """Construct one independent invocation, with its own CSV filename."""
    command = [sys.executable, os.path.expanduser(script.strip())]
    if enabled['-h']:
        return command + ['-h']
    for flag, _, _, _, _ in ARGUMENTS:
        if not enabled[flag] or (flag == '-csv' and recording is None):
            continue
        command.append(flag)
        if flag == '-csv':
            command.append(str(csv_override) if csv_override is not None else
                           str(csv_for_recording(recording, values['-csv'], values, enabled)))
        elif flag not in FLAG_ONLY:
            command.append(os.path.expanduser(values[flag].strip()))
    if not enabled['-h'] and recording is not None:
        command.append(recording)
    return command


def _scrollable_content(parent, padding=0):
    """A full-page vertical scrollbar without stealing nested list/tree scrolling."""
    canvas = tk.Canvas(parent, highlightthickness=0, borderwidth=0)
    scrollbar = ttk.Scrollbar(parent, orient='vertical', command=canvas.yview)
    canvas.pack(side='left', fill='both', expand=True)
    scrollbar.pack(side='right', fill='y')
    content = ttk.Frame(canvas, padding=padding)
    window = canvas.create_window((0, 0), window=content, anchor='nw')
    content.bind('<Configure>', lambda _: canvas.configure(scrollregion=canvas.bbox('all')))
    canvas.bind('<Configure>', lambda e: canvas.itemconfigure(window, width=e.width))
    canvas.configure(yscrollcommand=scrollbar.set)

    def wheel(event):
        widget = parent.winfo_containing(event.x_root, event.y_root)
        while widget is not None and widget is not content:
            # Let existing scrollable controls handle their own mouse wheel.
            if isinstance(widget, (tk.Canvas, tk.Listbox, tk.Text, tk.Scrollbar,
                                   ttk.Treeview, ttk.Scrollbar, ttk.Combobox)):
                return
            widget = widget.master
        if widget is not content:
            return
        if getattr(event, 'num', None) in (4, 5):
            steps = -1 if event.num == 4 else 1
        elif event.delta:
            steps = -int(event.delta / 120) or (-1 if event.delta > 0 else 1)
        else:
            return
        canvas.yview_scroll(steps, 'units')
        return 'break'

    for sequence in ('<MouseWheel>', '<Button-4>', '<Button-5>'):
        parent.bind_all(sequence, wheel, add='+')
    return content


class AcquisitionGUI(ROOT_CLASS):
    def __init__(self):
        super().__init__()
        self.title('Pocket Acquisition')
        self.geometry('1020x840')
        self.minsize(780, 600)
        self.process = None
        self.running = False
        self.stop_requested = threading.Event()
        self.output_queue = queue.Queue()
        self.status = tk.StringVar(value='Ready')
        self.script = tk.StringVar(value='./pocket_acq_custKasami.py')
        self.recordings: list[str] = []
        self.values = {flag: tk.StringVar(value=default) for flag, _, default, _, _ in ARGUMENTS}
        self.enabled = {flag: tk.BooleanVar(value=enabled) for flag, _, _, enabled, _ in ARGUMENTS}
        self.batch_input = tk.StringVar(value='')
        self.batch_extensions = tk.StringVar(value='.c64')
        self.batch_output = tk.StringVar(value='')
        self.batch_overwrite = tk.BooleanVar(value=False)
        self.batch_tints = [tk.StringVar(value=v) for v in ('10', '20', '30')]
        self.batch_toffs = [tk.StringVar(value=v) for v in ('0', '100', '500')]
        self.batch_cells = {(i, j): tk.BooleanVar(value=(i == 0 and j == 0))
                            for i in range(3) for j in range(3)}
        self.batch_count = tk.StringVar(value='')
        self.batch_status = tk.StringVar(value='Ready')
        self.batch_files_count = tk.StringVar(value='No input directory scanned')
        self.batch_file_selection = {}  # matching relative input path -> include
        self._batch_scanned_root = None
        self._batch_scanned_extensions = None
        self._batch_scan_after = None
        self._build()
        self._load_default()
        for var in [self.script, *self.values.values()]:
            var.trace_add('write', lambda *_: self._refresh_preview())
        self.batch_input.trace_add('write', lambda *_: self._schedule_batch_scan())
        self._refresh_preview()
        self.after(100, self._drain_output)

    def _build(self):
        notebook = ttk.Notebook(self)
        notebook.pack(fill='both', expand=True)
        single_tab = ttk.Frame(notebook)
        batch_tab = ttk.Frame(notebook)
        notebook.add(single_tab, text='Selected Recordings')
        notebook.add(batch_tab, text='Recursive Batch')
        single = _scrollable_content(single_tab)
        batch = _scrollable_content(batch_tab)
        files = ttk.LabelFrame(single, text='Recording files (selected manually)', padding=8)
        files.pack(fill='x', padx=12, pady=(12, 4))
        files.columnconfigure(1, weight=1)
        ttk.Label(files, text='Acquisition script').grid(row=0, column=0, sticky='w', padx=5, pady=3)
        ttk.Entry(files, textvariable=self.script).grid(row=0, column=1, sticky='ew', pady=3)
        ttk.Button(files, text='Browse...', command=lambda: self._browse(self.script, 'open')).grid(row=0, column=2, padx=5)

        self.recording_list = tk.Listbox(files, selectmode='extended', height=5)
        self.recording_list.grid(row=1, column=0, columnspan=2, sticky='nsew', padx=5, pady=4)
        list_scroll = ttk.Scrollbar(files, orient='vertical', command=self.recording_list.yview)
        list_scroll.grid(row=1, column=2, sticky='ns', pady=4)
        self.recording_list.configure(yscrollcommand=list_scroll.set)
        file_buttons = ttk.Frame(files)
        file_buttons.grid(row=2, column=0, columnspan=3, sticky='w')
        ttk.Button(file_buttons, text='Add files...', command=self._browse_recordings).pack(side='left', padx=4)
        ttk.Button(file_buttons, text='Remove selected', command=self._remove_selected).pack(side='left', padx=4)
        ttk.Button(file_buttons, text='Clear', command=self._clear_recordings).pack(side='left', padx=4)
        if DND_FILES:
            self.recording_list.drop_target_register(DND_FILES)
            self.recording_list.dnd_bind('<<Drop>>', self._on_drop)
            hint = 'Drag and drop recording files here, or use Add files...'
        else:
            hint = 'Add files... (install tkinterdnd2 to enable drag-and-drop)'
        ttk.Label(files, text=hint).grid(row=3, column=0, columnspan=3, sticky='w', padx=5)

        frame = ttk.LabelFrame(single, text='Arguments (check to include in command)', padding=8)
        frame.pack(fill='both', expand=True, padx=12, pady=4)
        canvas = tk.Canvas(frame, highlightthickness=0)
        scrollbar = ttk.Scrollbar(frame, orient='vertical', command=canvas.yview)
        inner = ttk.Frame(canvas)
        window = canvas.create_window((0, 0), window=inner, anchor='nw')
        inner.bind('<Configure>', lambda _: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda e: canvas.itemconfigure(window, width=e.width))
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side='left', fill='both', expand=True)
        scrollbar.pack(side='right', fill='y')
        inner.columnconfigure(2, weight=1)
        for row, (flag, label, _, _, kind) in enumerate(ARGUMENTS):
            ttk.Checkbutton(inner, variable=self.enabled[flag], command=self._refresh_preview).grid(row=row, column=0, padx=5, pady=3)
            ttk.Label(inner, text=f'{flag}  {label}').grid(row=row, column=1, sticky='w', padx=5)
            entry = ttk.Entry(inner, textvariable=self.values[flag])
            entry.grid(row=row, column=2, sticky='ew', padx=5, pady=3)
            if flag in FLAG_ONLY:
                entry.configure(state='disabled')
            if kind:
                ttk.Button(inner, text='Browse...', command=lambda f=flag, k=kind: self._browse(self.values[f], k)).grid(row=row, column=3, padx=5)

        ttk.Label(single, text='CSV folder tags: {toff}, {tint}, {prn}, {freq}, {fi}, {sig}, {sdr}, {stem}, {filename}, {ext}',
                  foreground='gray').pack(fill='x', padx=16)
        preview_frame = ttk.LabelFrame(single, text='Command preview (first recording)', padding=8)
        preview_frame.pack(fill='x', padx=12, pady=4)
        self.preview = tk.Text(preview_frame, height=3, wrap='word', state='disabled')
        self.preview.pack(fill='x')
        controls = ttk.Frame(single, padding=(12, 4))
        controls.pack(fill='x')
        self.run_button = ttk.Button(controls, text='Run batch', command=self._run)
        self.run_button.pack(side='left')
        self.stop_button = ttk.Button(controls, text='Stop', command=self._stop, state='disabled')
        self.stop_button.pack(side='left', padx=5)
        for label, action in (('Save As...', self._save), ('Save as Default', self._save_default),
                              ('Load...', self._load), ('Reset defaults', self._reset)):
            ttk.Button(controls, text=label, command=action).pack(side='left', padx=4)
        ttk.Label(controls, textvariable=self.status).pack(side='right')
        out_frame = ttk.LabelFrame(single, text='Output', padding=8)
        out_frame.pack(fill='both', expand=True, padx=12, pady=(4, 12))
        self.output = ScrolledText(out_frame, height=9, wrap='word')
        self.output.pack(fill='both', expand=True)
        self._build_batch_tab(batch)

    def _build_batch_tab(self, parent):
        directories = ttk.LabelFrame(parent, text='Recursive input scan and CSV destination', padding=8)
        directories.pack(fill='x', padx=12, pady=(12, 4))
        directories.columnconfigure(1, weight=1)
        for row, (label, var) in enumerate((('Input root', self.batch_input),
                                             ('Output root', self.batch_output))):
            ttk.Label(directories, text=label).grid(row=row, column=0, sticky='w', padx=6, pady=4)
            ttk.Entry(directories, textvariable=var).grid(row=row, column=1, sticky='ew', pady=4)
            ttk.Button(directories, text='Browse...',
                       command=lambda v=var: self._browse(v, 'directory')).grid(row=row, column=2, padx=6)

        ttk.Label(directories, text='File extensions').grid(row=2, column=0, sticky='w', padx=6, pady=4)
        extension_entry = ttk.Entry(directories, textvariable=self.batch_extensions)
        extension_entry.grid(row=2, column=1, sticky='ew', pady=4)
        extension_entry.bind('<Return>', lambda _: self._scan_batch_files())
        ttk.Button(directories, text='Search Again', command=self._scan_batch_files).grid(row=2, column=2, padx=6)
        ttk.Label(directories, text='Comma-separated, case-insensitive; e.g. .c64, .bin, *.iq',
                  foreground='gray').grid(row=3, column=1, sticky='w')

        # Draggable divider: allocate more height to either file tree or Tint/Toff matrix.
        self.batch_splitter = ttk.Panedwindow(parent, orient='vertical', height=560)
        self.batch_splitter.pack(fill='both', expand=True, padx=12, pady=4)
        files_pane = ttk.Frame(self.batch_splitter)
        matrix_pane = ttk.Frame(self.batch_splitter)
        self.batch_splitter.add(files_pane, weight=1)
        self.batch_splitter.add(matrix_pane, weight=1)

        viewer = ttk.LabelFrame(files_pane, text='Input files (click Process to toggle)', padding=8)
        viewer.pack(fill='both', expand=True)
        tree_font = tkfont.nametofont('TkDefaultFont')
        ttk.Style(self).configure('BatchFiles.Treeview', font=tree_font,
                                  rowheight=max(32, tree_font.metrics('linespace') + 12))
        self.batch_file_tree = ttk.Treeview(viewer, columns=('process', 'size'), height=7,
                                            style='BatchFiles.Treeview')
        self.batch_file_tree.heading('#0', text='Directory / recording')
        self.batch_file_tree.heading('process', text='Process')
        self.batch_file_tree.heading('size', text='Size (MiB)')
        self.batch_file_tree.column('#0', width=580, minwidth=240)
        self.batch_file_tree.column('process', width=75, stretch=False, anchor='center')
        self.batch_file_tree.column('size', width=90, stretch=False, anchor='e')
        file_vbar = ttk.Scrollbar(viewer, orient='vertical', command=self.batch_file_tree.yview)
        file_hbar = ttk.Scrollbar(viewer, orient='horizontal', command=self.batch_file_tree.xview)
        self.batch_file_tree.configure(yscrollcommand=file_vbar.set, xscrollcommand=file_hbar.set)
        self.batch_file_tree.grid(row=0, column=0, sticky='nsew')
        file_vbar.grid(row=0, column=1, sticky='ns')
        file_hbar.grid(row=1, column=0, sticky='ew')
        viewer.columnconfigure(0, weight=1)
        viewer.rowconfigure(0, weight=1)
        self.batch_file_tree.bind('<Button-1>', self._on_batch_file_click)
        self.batch_file_tree.bind('<space>', self._on_batch_file_space)
        file_actions = ttk.Frame(files_pane, padding=(0, 2))
        file_actions.pack(fill='x')
        ttk.Button(file_actions, text='Select all files', command=lambda: self._select_batch_files(True)).pack(side='left', padx=3)
        ttk.Button(file_actions, text='Deselect all files', command=lambda: self._select_batch_files(False)).pack(side='left', padx=3)
        ttk.Label(file_actions, textvariable=self.batch_files_count).pack(side='right')

        selection = ttk.LabelFrame(matrix_pane, text='Tint (rows, ms) x Toff (columns, ms)', padding=8)
        selection.pack(fill='both', expand=True)
        self.batch_canvas = tk.Canvas(selection, highlightthickness=0, height=230)
        hbar = ttk.Scrollbar(selection, orient='horizontal', command=self.batch_canvas.xview)
        vbar = ttk.Scrollbar(selection, orient='vertical', command=self.batch_canvas.yview)
        self.batch_matrix = ttk.Frame(self.batch_canvas)
        self.batch_canvas.create_window((0, 0), window=self.batch_matrix, anchor='nw')
        self.batch_matrix.bind('<Configure>', lambda e: self.batch_canvas.configure(
            scrollregion=self.batch_canvas.bbox('all')))
        self.batch_canvas.configure(xscrollcommand=hbar.set, yscrollcommand=vbar.set)
        self.batch_canvas.grid(row=0, column=0, sticky='nsew')
        vbar.grid(row=0, column=1, sticky='ns')
        hbar.grid(row=1, column=0, sticky='ew')
        selection.rowconfigure(0, weight=1)
        selection.columnconfigure(0, weight=1)
        self._rebuild_batch_matrix()

        actions = ttk.Frame(matrix_pane, padding=(0, 4))
        actions.pack(fill='x')
        for label, callback in (('Add Tint', self._add_tint), ('Add Toff', self._add_toff),
                                ('Select all', lambda: self._batch_select_all(True)),
                                ('Clear all', lambda: self._batch_select_all(False))):
            ttk.Button(actions, text=label, command=callback).pack(side='left', padx=3)
        ttk.Label(actions, textvariable=self.batch_count).pack(side='right')

        runbar = ttk.Frame(parent, padding=(12, 6))
        runbar.pack(fill='x')
        ttk.Button(runbar, text='Preview Batch', command=self._preview_batch).pack(side='left', padx=4)
        self.batch_run_button = ttk.Button(runbar, text='Run Recursive Batch', command=self._run_recursive_batch)
        self.batch_run_button.pack(side='left', padx=4)
        self.batch_stop_button = ttk.Button(runbar, text='Stop', command=self._stop, state='disabled')
        self.batch_stop_button.pack(side='left', padx=4)
        ttk.Checkbutton(runbar, text='Overwrite valid existing CSVs',
                        variable=self.batch_overwrite).pack(side='left', padx=12)
        ttk.Label(runbar, textvariable=self.batch_status).pack(side='right')
        ttk.Label(parent, text='Other acquisition flags come from Selected Recordings; -np is forced for this batch.',
                  foreground='gray').pack(anchor='w', padx=16)
        console = ttk.LabelFrame(parent, text='Recursive batch progress', padding=8)
        console.pack(fill='both', expand=True, padx=12, pady=(4, 12))
        self.batch_output_text = ScrolledText(console, height=9, wrap='word')
        self.batch_output_text.pack(fill='both', expand=True)

    def _schedule_batch_scan(self):
        if self._batch_scan_after is not None:
            self.after_cancel(self._batch_scan_after)
        self._batch_scan_after = self.after(500, self._scan_batch_files)

    def _scan_batch_files(self, preset_files=None):
        self._batch_scan_after = None
        text = self.batch_input.get().strip()
        root = Path(os.path.expanduser(text)).resolve() if text else None
        if root is None or not root.is_dir():
            self.batch_file_tree.delete(*self.batch_file_tree.get_children())
            self.batch_file_selection = {}
            self._batch_scanned_root = None
            self._batch_scanned_extensions = None
            self.batch_files_count.set('Select a valid input root')
            return False
        try:
            extensions = self.batch_extensions.get()
            sources = discover_recordings(root, extensions)
            relative = [p.relative_to(root).as_posix() for p in sources]
            if preset_files is not None:
                missing = set(preset_files) - set(relative)
                if missing:
                    raise ValueError('Selected file(s) no longer present: ' + ', '.join(sorted(missing)[:5]))
            old = self.batch_file_selection if root == self._batch_scanned_root else {}
            self.batch_file_selection = {rel: (rel in preset_files if preset_files is not None
                                               else old.get(rel, True)) for rel in relative}
            self._batch_scanned_root = root
            self._batch_scanned_extensions = extensions
            tree = self.batch_file_tree
            tree.delete(*tree.get_children())
            for source, rel in zip(sources, relative):
                parent = ''
                parts = rel.split('/')
                for n, segment in enumerate(parts[:-1], 1):
                    folder_id = 'dir:' + '/'.join(parts[:n])
                    if not tree.exists(folder_id):
                        tree.insert(parent, 'end', iid=folder_id, text=segment, open=True)
                    parent = folder_id
                tree.insert(parent, 'end', iid='file:' + rel, text=parts[-1],
                            values=('☑' if self.batch_file_selection[rel] else '☐',
                                    f'{source.stat().st_size / 1048576:.1f}'))
            self._refresh_batch_file_count()
            return True
        except (OSError, ValueError) as error:
            messagebox.showerror('Input scan failed', str(error))
            return False

    def _refresh_batch_file_count(self):
        selected = sum(self.batch_file_selection.values())
        self.batch_files_count.set(f'{selected} selected / {len(self.batch_file_selection)} matching files')

    def _toggle_batch_file(self, item):
        if not item.startswith('file:'):
            return
        rel = item[5:]
        if rel not in self.batch_file_selection:
            return
        checked = not self.batch_file_selection[rel]
        self.batch_file_selection[rel] = checked
        self.batch_file_tree.set(item, 'process', '☑' if checked else '☐')
        self._refresh_batch_file_count()

    def _on_batch_file_click(self, event):
        tree = self.batch_file_tree
        if tree.identify_region(event.x, event.y) == 'cell' and tree.identify_column(event.x) == '#1':
            item = tree.identify_row(event.y)
            if item.startswith('file:'):
                self._toggle_batch_file(item)
                return 'break'

    def _on_batch_file_space(self, _event):
        for item in self.batch_file_tree.selection():
            self._toggle_batch_file(item)
        return 'break'

    def _select_batch_files(self, checked):
        for rel in self.batch_file_selection:
            self.batch_file_selection[rel] = checked
            self.batch_file_tree.set('file:' + rel, 'process', '☑' if checked else '☐')
        self._refresh_batch_file_count()

    def _rebuild_batch_matrix(self):
        for child in self.batch_matrix.winfo_children():
            child.destroy()
        ttk.Label(self.batch_matrix, text='Tint / Toff').grid(row=0, column=0, padx=8, pady=4)
        self._batch_col_controls = []
        self._batch_row_controls = []
        for j, var in enumerate(self.batch_toffs):
            frame = ttk.Frame(self.batch_matrix)
            frame.grid(row=0, column=j+1, padx=5, pady=3)
            ttk.Entry(frame, textvariable=var, width=10).pack()
            check = tk.BooleanVar()
            self._batch_col_controls.append(check)
            ttk.Checkbutton(frame, text='All', variable=check,
                            command=lambda col=j, c=check: self._select_batch_col(col, c.get())).pack(side='left')
            ttk.Button(frame, text='x', width=2,
                       command=lambda col=j: self._remove_toff(col)).pack(side='left')
        for i, var in enumerate(self.batch_tints):
            frame = ttk.Frame(self.batch_matrix)
            frame.grid(row=i+1, column=0, padx=5, pady=3)
            ttk.Entry(frame, textvariable=var, width=10).pack(side='left')
            check = tk.BooleanVar()
            self._batch_row_controls.append(check)
            ttk.Checkbutton(frame, text='All', variable=check,
                            command=lambda row=i, c=check: self._select_batch_row(row, c.get())).pack(side='left')
            ttk.Button(frame, text='x', width=2,
                       command=lambda row=i: self._remove_tint(row)).pack(side='left')
            for j in range(len(self.batch_toffs)):
                ttk.Checkbutton(self.batch_matrix, variable=self.batch_cells[i, j],
                                command=self._refresh_batch_checks).grid(row=i+1, column=j+1, pady=5)
        self._refresh_batch_checks()

    def _refresh_batch_checks(self):
        for i, check in enumerate(self._batch_row_controls):
            check.set(all(self.batch_cells[i, j].get() for j in range(len(self.batch_toffs))))
        for j, check in enumerate(self._batch_col_controls):
            check.set(all(self.batch_cells[i, j].get() for i in range(len(self.batch_tints))))
        selected = sum(cell.get() for cell in self.batch_cells.values())
        self.batch_count.set(f'{selected} selected combinations')

    def _select_batch_row(self, row, checked):
        for j in range(len(self.batch_toffs)):
            self.batch_cells[row, j].set(checked)
        self._refresh_batch_checks()

    def _select_batch_col(self, col, checked):
        for i in range(len(self.batch_tints)):
            self.batch_cells[i, col].set(checked)
        self._refresh_batch_checks()

    def _batch_select_all(self, checked):
        for cell in self.batch_cells.values():
            cell.set(checked)
        self._refresh_batch_checks()

    def _add_tint(self):
        old = len(self.batch_tints)
        self.batch_tints.append(tk.StringVar(value=str((old+1)*10)))
        for j in range(len(self.batch_toffs)):
            self.batch_cells[old, j] = tk.BooleanVar(value=False)
        self._rebuild_batch_matrix()

    def _add_toff(self):
        old = len(self.batch_toffs)
        self.batch_toffs.append(tk.StringVar(value=str(old*100)))
        for i in range(len(self.batch_tints)):
            self.batch_cells[i, old] = tk.BooleanVar(value=False)
        self._rebuild_batch_matrix()

    def _remove_tint(self, row):
        if len(self.batch_tints) <= 1:
            return
        old = self.batch_cells
        del self.batch_tints[row]
        self.batch_cells = {(i, j): old[i if i < row else i+1, j]
                            for i in range(len(self.batch_tints)) for j in range(len(self.batch_toffs))}
        self._rebuild_batch_matrix()

    def _remove_toff(self, col):
        if len(self.batch_toffs) <= 1:
            return
        old = self.batch_cells
        del self.batch_toffs[col]
        self.batch_cells = {(i, j): old[i, j if j < col else j+1]
                            for i in range(len(self.batch_tints)) for j in range(len(self.batch_toffs))}
        self._rebuild_batch_matrix()

    def _batch_configuration(self):
        return {'input_root': self.batch_input.get(), 'output_root': self.batch_output.get(),
                'tints': [v.get() for v in self.batch_tints],
                'toffs': [v.get() for v in self.batch_toffs],
                'selected': [[self.batch_cells[i, j].get() for j in range(len(self.batch_toffs))]
                             for i in range(len(self.batch_tints))],
                'extensions': self.batch_extensions.get(),
                'selected_files': [rel for rel, included in self.batch_file_selection.items() if included]
                    if (self._batch_scanned_root == Path(os.path.expanduser(self.batch_input.get())).resolve()
                        and self._batch_scanned_extensions == self.batch_extensions.get())
                    else None,
                'overwrite': self.batch_overwrite.get()}

    def _load_batch_configuration(self, batch):
        if not isinstance(batch, dict):
            raise ValueError('batch must be a JSON object')
        tints, toffs = batch.get('tints', []), batch.get('toffs', [])
        selected = batch.get('selected', [])
        if not tints or not toffs or len(selected) != len(tints) or any(
                not isinstance(row, list) or len(row) != len(toffs) or
                any(not isinstance(value, bool) for value in row) for row in selected):
            raise ValueError('Invalid batch matrix in JSON preset')
        self.batch_input.set(str(batch.get('input_root', '')))
        self.batch_output.set(str(batch.get('output_root', '')))
        self.batch_overwrite.set(bool(batch.get('overwrite', False)))
        self.batch_tints = [tk.StringVar(value=str(x)) for x in tints]
        self.batch_toffs = [tk.StringVar(value=str(x)) for x in toffs]
        self.batch_cells = {(i, j): tk.BooleanVar(value=selected[i][j])
                            for i in range(len(tints)) for j in range(len(toffs))}
        self._rebuild_batch_matrix()
        self.batch_extensions.set(str(batch.get('extensions', '.c64')))
        selected_files = batch.get('selected_files')
        if selected_files is not None and (not isinstance(selected_files, list) or
                any(not isinstance(value, str) for value in selected_files)):
            raise ValueError('selected_files must be a list of relative input filenames')
        self._scan_batch_files(preset_files=selected_files)

    def _preview_batch(self):
        if not self._scan_batch_files():
            return
        try:
            root, output, sources, pairs, jobs = prepare_batch(self._configuration())
        except (ValueError, OSError) as error:
            messagebox.showerror('Invalid batch', str(error))
            return
        sample = '\n'.join(str(job.target) for job in jobs[:3])
        messagebox.showinfo('Batch preview',
            f'{len(sources)} .c64 recording(s)\n{len(pairs)} selected combinations\n'
            f'{len(jobs)} acquisition jobs\n\nOutput root: {output}\n\nFirst outputs:\n{sample}')

    def _run_recursive_batch(self):
        if self.running or not self._scan_batch_files():
            return
        config = self._configuration()
        try:
            root, output, sources, pairs, jobs = prepare_batch(config)
            script = Path(os.path.expanduser(config['script']))
            if not script.is_absolute():
                script = BASE_DIR / script
            if not script.is_file():
                raise ValueError(f'Acquisition script missing: {script}')
        except (ValueError, OSError) as error:
            messagebox.showerror('Invalid batch', str(error))
            return
        if not messagebox.askyesno('Run recursive batch?',
                f'Process {len(sources)} recordings x {len(pairs)} combinations = {len(jobs)} jobs?\n'
                'Valid existing outputs will be skipped unless overwrite is enabled.'):
            return
        self.running = True
        self.stop_requested.clear()
        self.batch_output_text.delete('1.0', 'end')
        self.batch_status.set(f'Running 0/{len(jobs)}')
        self.batch_run_button.configure(state='disabled')
        self.batch_stop_button.configure(state='normal')
        self.run_button.configure(state='disabled')
        threading.Thread(target=self._recursive_worker, args=(config,), daemon=True).start()

    def _recursive_worker(self, config):
        try:
            outcome = run_batch(config, build_command,
                on_output=lambda text: self.output_queue.put(('batch_output', text)),
                on_progress=lambda index, total, job, status, counts: self.output_queue.put(
                    ('batch_progress', (index, total, job, status))),
                set_process=lambda process: setattr(self, 'process', process),
                stop_event=self.stop_requested)
            self.output_queue.put(('batch_done', outcome))
        except Exception as error:
            self.output_queue.put(('batch_error', str(error)))

    def _browse(self, var, kind):
        current = Path(os.path.expanduser(var.get() or DEFAULT_RECORDING))
        directory = current if current.is_dir() else current.parent
        kwargs = {'initialdir': str(directory if directory.is_dir() else Path.home())}
        if kind == 'directory':
            selected = filedialog.askdirectory(**kwargs)
        else:
            selected = filedialog.askopenfilename(**kwargs)
        if selected:
            var.set(selected)

    def _browse_recordings(self):
        initial = Path(self.recordings[-1]).parent if self.recordings else Path(DEFAULT_RECORDING)
        selected = filedialog.askopenfilenames(initialdir=str(initial if initial.is_dir() else Path.home()),
            filetypes=[('Recordings', '*.c64 *.bin *.iq *.dat *.raw'), ('All files', '*')])
        self._add_recordings(selected)

    def _on_drop(self, event):
        self._add_recordings(self.tk.splitlist(event.data))

    def _add_recordings(self, paths):
        existing = set(self.recordings)
        skipped = []
        for path in paths:
            source = Path(os.path.expanduser(path)).resolve()
            if not source.is_file():
                skipped.append(str(source))
            elif str(source) not in existing:
                self.recordings.append(str(source))
                self.recording_list.insert('end', str(source))
                existing.add(str(source))
        if skipped:
            messagebox.showwarning('Skipped inputs', 'Not a file:\n' + '\n'.join(skipped[:10]))
        self._refresh_preview()

    def _remove_selected(self):
        for index in reversed(self.recording_list.curselection()):
            self.recording_list.delete(index)
            del self.recordings[index]
        self._refresh_preview()

    def _clear_recordings(self):
        self.recordings.clear()
        self.recording_list.delete(0, 'end')
        self._refresh_preview()

    def _set_recordings(self, paths):
        self._clear_recordings()
        for path in dict.fromkeys(paths):
            source = str(Path(os.path.expanduser(path)).resolve())
            self.recordings.append(source)
            self.recording_list.insert('end', source)
        self._refresh_preview()

    def _command(self, recording=None):
        return build_command(self.script.get(),
            {flag: var.get() for flag, var in self.values.items()},
            {flag: var.get() for flag, var in self.enabled.items()},
            recording if recording is not None else (self.recordings[0] if self.recordings else None))

    def _refresh_preview(self):
        try:
            preview = shlex.join(self._command())
        except ValueError as error:
            preview = f'Output folder template error: {error}'
        if len(self.recordings) > 1 and not self.enabled['-h'].get():
            preview += f'\n... and {len(self.recordings) - 1} more recording(s), each with a matching CSV filename.'
        self.preview.configure(state='normal')
        self.preview.delete('1.0', 'end')
        self.preview.insert('1.0', preview)
        self.preview.configure(state='disabled')

    def _run(self):
        if self.running:
            return
        script = Path(os.path.expanduser(self.script.get().strip()))
        if not script.is_absolute():
            script = BASE_DIR / script
        if not script.is_file():
            messagebox.showerror('Missing script', f'Could not find:\n{script}')
            return
        help_only = self.enabled['-h'].get()
        if not help_only and not self.recordings:
            messagebox.showerror('Missing recordings', 'Add one or more recording files.')
            return
        for recording in self.recordings if not help_only else []:
            if not Path(recording).is_file():
                messagebox.showerror('Missing recording', f'Could not find:\n{recording}')
                return
        for flag, _, _, _, _ in ARGUMENTS:
            if (self.enabled[flag].get() and flag not in FLAG_ONLY and flag != '-csv'
                    and not self.values[flag].get().strip()):
                messagebox.showerror('Missing argument', f'Enter a value for {flag} or disable it.')
                return

        inputs = [] if help_only else list(self.recordings)
        output_dir = self.values['-csv'].get()
        values = {flag: var.get() for flag, var in self.values.items()}
        enabled = {flag: var.get() for flag, var in self.enabled.items()}
        if self.enabled['-csv'].get() and not help_only:
            try:
                destinations = [csv_for_recording(src, output_dir, values, enabled) for src in inputs]
            except ValueError as error:
                messagebox.showerror('Invalid output folder template', str(error))
                return
            if len(set(destinations)) != len(destinations):
                messagebox.showerror('Duplicate CSV filenames',
                    'Two recordings would produce the same output CSV.\n'
                    'Use separate input folders (leave CSV folder blank) or rename the recordings.')
                return
            if any(output in {Path(src).resolve() for src in inputs} for output in destinations):
                messagebox.showerror('CSV conflicts with input',
                    'A CSV output path matches an input file; select another output folder.')
                return
            folders = {p.parent for p in destinations}
            for folder in folders:
                if folder.exists() and not folder.is_dir():
                    messagebox.showerror('Invalid output folder', f'Not a directory:\n{folder}')
                    return
            existing = [p for p in destinations if p.exists()]
            if existing:
                displayed = '\n'.join(str(p) for p in existing[:8])
                if len(existing) > 8:
                    displayed += f'\n... and {len(existing) - 8} more'
                if not messagebox.askyesno('Overwrite CSV files?',
                        f'{len(existing)} output CSV file(s) already exist:\n\n{displayed}\n\nOverwrite all?'):
                    return
            try:
                for folder in folders:
                    folder.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                messagebox.showerror('Cannot create output folder', str(error))
                return

        try:
            if help_only:
                commands = [self._command(None)]
            else:
                commands = [self._command(recording) for recording in inputs]
        except ValueError as error:
            messagebox.showerror('Invalid output folder template', str(error))
            return
        self.output.delete('1.0', 'end')
        self.running = True
        self.stop_requested.clear()
        self.status.set(f'Running 0/{len(commands)}')
        self.run_button.configure(state='disabled')
        self.stop_button.configure(state='normal')
        threading.Thread(target=self._worker, args=(commands,), daemon=True).start()

    def _worker(self, commands):
        succeeded = failed = 0
        try:
            for index, command in enumerate(commands, 1):
                if self.stop_requested.is_set():
                    break
                self.output_queue.put(('status', f'Running {index}/{len(commands)}'))
                self.output_queue.put(('output', f'\n[{index}/{len(commands)}] $ {shlex.join(command)}\n'))
                try:
                    self.process = subprocess.Popen(command, cwd=BASE_DIR,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
                    if self.stop_requested.is_set() and self.process.poll() is None:
                        self.process.terminate()
                    assert self.process.stdout is not None
                    for line in self.process.stdout:
                        self.output_queue.put(('output', line))
                    code = self.process.wait()
                    succeeded += (code == 0)
                    failed += (code != 0)
                    self.output_queue.put(('output', f'Process exited with status {code}.\n'))
                except OSError as error:
                    failed += 1
                    self.output_queue.put(('output', f'Could not start acquisition: {error}\n'))
                finally:
                    self.process = None
        finally:
            self.output_queue.put(('done', (succeeded, failed, self.stop_requested.is_set())))

    def _drain_output(self):
        try:
            while True:
                kind, item = self.output_queue.get_nowait()
                if kind == 'done':
                    success, failed, stopped = item
                    self.status.set(f'{"Stopped" if stopped else "Finished"}: {success} OK, {failed} failed')
                    self.running = False
                    self.run_button.configure(state='normal')
                    self.stop_button.configure(state='disabled')
                elif kind == 'status':
                    self.status.set(item)
                elif kind == 'batch_output':
                    self.batch_output_text.insert('end', item)
                    self.batch_output_text.see('end')
                elif kind == 'batch_progress':
                    index, total, job, result = item
                    self.batch_status.set(f'{index}/{total} - {result}')
                    self.batch_output_text.insert('end',
                        f'[{index}/{total}] {result}: {job.source.name}; tint={job.tint}, toff={job.toff}\n')
                    self.batch_output_text.see('end')
                elif kind in ('batch_done', 'batch_error'):
                    self.running = False
                    self.process = None
                    self.batch_run_button.configure(state='normal')
                    self.batch_stop_button.configure(state='disabled')
                    self.run_button.configure(state='normal')
                    if kind == 'batch_done':
                        counts = item['counts']
                        text = ', '.join(f'{k}={v}' for k, v in counts.items() if v)
                        self.batch_status.set('Stopped' if item['stopped'] else 'Finished')
                        self.batch_output_text.insert('end',
                            f'\nBatch {item["run_id"]}: {text}\nSummary: {item["summary"]}\n')
                    else:
                        self.batch_status.set('Batch failed')
                        self.batch_output_text.insert('end', f'\nBatch failed: {item}\n')
                else:
                    self.output.insert('end', item)
                    self.output.see('end')
        except queue.Empty:
            pass
        self.after(100, self._drain_output)

    def _stop(self):
        if self.running:
            self.stop_requested.set()
            self.status.set('Stopping...')
            self.batch_status.set('Stopping...')
            process = self.process
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass

    def _configuration(self):
        return {'script': self.script.get(), 'recordings': list(self.recordings),
                'values': {k: v.get() for k, v in self.values.items()},
                'enabled': {k: v.get() for k, v in self.enabled.items()},
                'batch': self._batch_configuration()}

    def _write_config(self, path):
        if self.batch_input.get().strip() and not self._scan_batch_files():
            return
        target = Path(path)
        if target.exists() and not messagebox.askyesno('Overwrite parameters?',
                f'Overwrite existing file?\n{target}'):
            return
        try:
            target.write_text(json.dumps(self._configuration(), indent=2) + '\n', encoding='utf-8')
            self.status.set(f'Parameters saved: {target.name}')
        except OSError as error:
            messagebox.showerror('Save failed', str(error))

    def _save(self):
        path = filedialog.asksaveasfilename(defaultextension='.json', initialfile='pocket_acq_params.json',
                                            filetypes=[('JSON files', '*.json'), ('All files', '*')])
        if path:
            self._write_config(path)

    def _save_default(self):
        self._write_config(DEFAULT_CONFIG)

    def _apply_configuration(self, config):
        if not isinstance(config, dict):
            raise ValueError('Expected JSON object')
        if 'values' not in config:
            # Accept presets from the original acquisition GUI.
            old = {'freq': '-f', 'if': '-fi', 'prn': '-prn', 'toff': '-toff',
                   'tint': '-tint', 'sdr': '-sdr', 'csv': '-csv'}
            for oldkey, flag in old.items():
                if oldkey in config:
                    value = str(config[oldkey])
                    if flag == '-csv' and Path(value).suffix.lower() == '.csv':
                        value = str(Path(value).parent)
                    self.values[flag].set(value)
            if 'script' in config: self.script.set(str(config['script']))
            if 'wm' in config: self._set_recordings([str(config['wm'])])
            if 'watermark_enabled' in config: self.enabled['-wm'].set(bool(config['watermark_enabled']))
            if 'no_plot' in config: self.enabled['-np'].set(bool(config['no_plot']))
            if 'log_enabled' in config: self.enabled['-l'].set(bool(config['log_enabled']))
            if 'iq' in config: self.enabled['-IQ'].set(str(config['iq']) == '2')
        else:
            values = config['values']
            enabled = config.get('enabled', {})
            if not isinstance(values, dict) or not isinstance(enabled, dict):
                raise ValueError('values and enabled must be objects')
            sources = config.get('recordings', [config['recording']] if config.get('recording') else [])
            if not isinstance(sources, list) or not all(isinstance(p, str) for p in sources):
                raise ValueError('recordings must be a list of file paths')
            for flag, value in enabled.items():
                if flag in self.enabled and not isinstance(value, bool):
                    raise ValueError(f'{flag} enabled must be boolean')
            self.script.set(str(config.get('script', self.script.get())))
            self._set_recordings(sources)
            for flag, value in values.items():
                if flag in self.values:
                    value = str(value)
                    if flag == '-csv' and Path(value).suffix.lower() == '.csv':
                        value = str(Path(value).parent)
                    self.values[flag].set(value)
            for flag, value in enabled.items():
                if flag in self.enabled:
                    self.enabled[flag].set(value)
        if 'batch' in config:
            self._load_batch_configuration(config['batch'])
        self._refresh_preview()
        self.status.set('Parameters loaded')

    def _load_file(self, path):
        self._apply_configuration(json.loads(Path(path).read_text(encoding='utf-8')))

    def _load_default(self):
        if DEFAULT_CONFIG.is_file():
            try:
                self._load_file(DEFAULT_CONFIG)
            except (OSError, ValueError, TypeError) as error:
                messagebox.showwarning('Default parameters',
                                       f'Could not load {DEFAULT_CONFIG}:\n{error}')

    def _load(self):
        path = filedialog.askopenfilename(filetypes=[('JSON files', '*.json'), ('All files', '*')])
        if path:
            try:
                self._load_file(path)
            except (OSError, ValueError, TypeError) as error:
                messagebox.showerror('Load failed', str(error))

    def _reset(self):
        self.script.set('./pocket_acq_custKasami.py')
        self._clear_recordings()
        for flag, _, default, enabled, _ in ARGUMENTS:
            self.values[flag].set(default)
            self.enabled[flag].set(enabled)
        self.batch_input.set('')
        self.batch_output.set('')
        self.batch_extensions.set('.c64')
        self.batch_overwrite.set(False)
        self.batch_file_selection = {}
        self._batch_scanned_root = None
        self._batch_scanned_extensions = None
        self.batch_file_tree.delete(*self.batch_file_tree.get_children())
        self._refresh_batch_file_count()
        self.batch_tints = [tk.StringVar(value=v) for v in ('10', '20', '30')]
        self.batch_toffs = [tk.StringVar(value=v) for v in ('0', '100', '500')]
        self.batch_cells = {(i, j): tk.BooleanVar(value=(i == 0 and j == 0))
                            for i in range(3) for j in range(3)}
        self._rebuild_batch_matrix()
        self.status.set('Ready')
        self._refresh_preview()


def main(argv=None):
    parser = argparse.ArgumentParser(description='PocketSDR acquisition GUI and headless recursive batch runner')
    parser.add_argument('--batch-config', type=Path, help='Run JSON batch configuration without showing GUI')
    parser.add_argument('--batch-preview', action='store_true', help='Preview selected batch jobs without running')
    parser.add_argument('--batch-overwrite', action='store_true', help='Re-run valid existing CSV files')
    args = parser.parse_args(argv)
    if args.batch_config:
        try:
            config = json.loads(args.batch_config.read_text(encoding='utf-8'))
            root, output, sources, pairs, jobs = prepare_batch(config)
            print(f'{len(sources)} recordings x {len(pairs)} combinations = {len(jobs)} jobs')
            print(f'Input: {root}\nOutput: {output}')
            if args.batch_preview:
                for job in jobs[:10]:
                    print(f'{job.source} -> {job.target}')
                return 0
            stop = threading.Event()
            active = [None]
            def interrupt(_signal, _frame):
                stop.set()
                if active[0] is not None and active[0].poll() is None:
                    active[0].terminate()
            previous = signal.signal(signal.SIGINT, interrupt)
            try:
                result = run_batch(config, build_command,
                    on_progress=lambda index, total, job, status, counts: print(
                        f'[{index}/{total}] {status}: {job.source.name}; tint={job.tint}, toff={job.toff}', flush=True),
                    on_output=lambda line: print(line, end='', flush=True),
                    set_process=lambda process: active.__setitem__(0, process), stop_event=stop,
                    force=True if args.batch_overwrite else None)
            finally:
                signal.signal(signal.SIGINT, previous)
            print(f'Summary: {result["summary"]}')
            return int(result['stopped'] or any(result['counts'][key] for key in
                                            ('FAILED', 'INVALID_OUTPUT')))
        except (OSError, ValueError, TypeError, KeyError) as error:
            parser.exit(1, f'Batch configuration error: {error}\n')
    if args.batch_preview or args.batch_overwrite:
        parser.error('--batch-preview/--batch-overwrite require --batch-config')
    AcquisitionGUI().mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
