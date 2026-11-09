#!/usr/bin/env python3
"""Tkinter GUI for PocketSDR acquisition: batch recordings and JSON presets."""
from __future__ import annotations

import json
import os
import queue
import shlex
import string
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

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


def build_command(script: str, values: dict, enabled: dict, recording: str | None) -> list[str]:
    """Construct one independent invocation, with its own CSV filename."""
    command = [sys.executable, os.path.expanduser(script.strip())]
    if enabled['-h']:
        return command + ['-h']
    for flag, _, _, _, _ in ARGUMENTS:
        if not enabled[flag] or (flag == '-csv' and recording is None):
            continue
        command.append(flag)
        if flag == '-csv':
            command.append(str(csv_for_recording(recording, values['-csv'], values, enabled)))
        elif flag not in FLAG_ONLY:
            command.append(os.path.expanduser(values[flag].strip()))
    if not enabled['-h'] and recording is not None:
        command.append(recording)
    return command


class AcquisitionGUI(ROOT_CLASS):
    def __init__(self):
        super().__init__()
        self.title('Pocket Acquisition')
        self.geometry('960x820')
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
        self._build()
        self._load_default()
        for var in [self.script, *self.values.values()]:
            var.trace_add('write', lambda *_: self._refresh_preview())
        self._refresh_preview()
        self.after(100, self._drain_output)

    def _build(self):
        files = ttk.LabelFrame(self, text='Recording files (batch input)', padding=8)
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

        frame = ttk.LabelFrame(self, text='Arguments (check to include in command)', padding=8)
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

        ttk.Label(self, text='CSV folder tags: {toff}, {tint}, {prn}, {freq}, {fi}, {sig}, {sdr}, {stem}, {filename}, {ext}',
                  foreground='gray').pack(fill='x', padx=16)
        preview_frame = ttk.LabelFrame(self, text='Command preview (first recording)', padding=8)
        preview_frame.pack(fill='x', padx=12, pady=4)
        self.preview = tk.Text(preview_frame, height=3, wrap='word', state='disabled')
        self.preview.pack(fill='x')
        controls = ttk.Frame(self, padding=(12, 4))
        controls.pack(fill='x')
        self.run_button = ttk.Button(controls, text='Run batch', command=self._run)
        self.run_button.pack(side='left')
        self.stop_button = ttk.Button(controls, text='Stop', command=self._stop, state='disabled')
        self.stop_button.pack(side='left', padx=5)
        for label, action in (('Save As...', self._save), ('Save as Default', self._save_default),
                              ('Load...', self._load), ('Reset defaults', self._reset)):
            ttk.Button(controls, text=label, command=action).pack(side='left', padx=4)
        ttk.Label(controls, textvariable=self.status).pack(side='right')
        out_frame = ttk.LabelFrame(self, text='Output', padding=8)
        out_frame.pack(fill='both', expand=True, padx=12, pady=(4, 12))
        self.output = ScrolledText(out_frame, height=9, wrap='word')
        self.output.pack(fill='both', expand=True)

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
            process = self.process
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass

    def _configuration(self):
        return {'script': self.script.get(), 'recordings': list(self.recordings),
                'values': {k: v.get() for k, v in self.values.items()},
                'enabled': {k: v.get() for k, v in self.enabled.items()}}

    def _write_config(self, path):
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
        self.status.set('Ready')
        self._refresh_preview()


if __name__ == '__main__':
    AcquisitionGUI().mainloop()
