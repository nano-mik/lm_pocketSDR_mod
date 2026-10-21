#!/usr/bin/env python3
"""PocketSDR CSV-to-Excel converter: headless CLI by default, GUI with -gui."""
from __future__ import annotations

import argparse
import queue
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    DND_AVAILABLE = True
except ImportError:
    TkinterDnD = None
    DND_AVAILABLE = False

try:
    from pocket_csv_to_excel import make_workbook
    IMPORT_ERROR = None
except ImportError as exc:
    make_workbook = None
    IMPORT_ERROR = exc


class ConverterGUI(TkinterDnD.Tk if DND_AVAILABLE else tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('PocketSDR CSV to Excel')
        self.geometry('760x510')
        self.minsize(620, 400)
        self.paths = []
        self.output = tk.StringVar(value=str(Path.cwd() / 'pocket_acquisition_charts.xlsx'))
        self.status = tk.StringVar(value='Ready')
        self.events = queue.Queue()
        self._build()
        self.after(100, self._poll)

    def _build(self):
        frame = ttk.Frame(self, padding=14)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='Input acquisition CSV files').pack(anchor='w')
        files_frame = ttk.Frame(frame)
        files_frame.pack(fill='both', expand=True, pady=(5, 7))
        self.listbox = tk.Listbox(files_frame, selectmode='extended', height=10)
        self.listbox.pack(side='left', fill='both', expand=True)
        scroll = ttk.Scrollbar(files_frame, orient='vertical', command=self.listbox.yview)
        scroll.pack(side='right', fill='y')
        self.listbox.configure(yscrollcommand=scroll.set)
        if DND_AVAILABLE:
            self.listbox.drop_target_register(DND_FILES)
            self.listbox.dnd_bind('<<Drop>>', self._on_drop)
            ttk.Label(frame, text='Drag and drop CSV files onto the list above').pack(anchor='w')
        else:
            ttk.Label(frame, text='For drag and drop: pip install tkinterdnd2').pack(anchor='w')

        file_buttons = ttk.Frame(frame)
        file_buttons.pack(fill='x', pady=(0, 12))
        ttk.Button(file_buttons, text='Add CSV files…', command=self._add).pack(side='left')
        ttk.Button(file_buttons, text='Remove selected', command=self._remove).pack(side='left', padx=6)
        ttk.Button(file_buttons, text='Clear', command=self._clear).pack(side='left')

        ttk.Label(frame, text='Output Excel workbook (.xlsx)').pack(anchor='w')
        output_frame = ttk.Frame(frame)
        output_frame.pack(fill='x', pady=(5, 14))
        ttk.Entry(output_frame, textvariable=self.output).pack(side='left', fill='x', expand=True)
        ttk.Button(output_frame, text='Browse…', command=self._browse_output).pack(side='left', padx=(8, 0))

        controls = ttk.Frame(frame)
        controls.pack(fill='x')
        self.convert_button = ttk.Button(controls, text='Generate Excel charts', command=self._convert)
        self.convert_button.pack(side='left')
        self.progress = ttk.Progressbar(controls, mode='indeterminate', length=130)
        self.progress.pack(side='left', padx=12)
        ttk.Label(controls, textvariable=self.status).pack(side='right')

        ttk.Label(frame, text='Log').pack(anchor='w', pady=(16, 4))
        self.log = tk.Text(frame, height=6, state='disabled', wrap='word')
        self.log.pack(fill='both', expand=True)

    def _add_paths(self, names):
        known = {str(p) for p in self.paths}
        skipped = 0
        for name in names:
            path = Path(name).expanduser().resolve()
            if not path.is_file() or path.suffix.lower() != '.csv':
                skipped += 1
                continue
            if str(path) not in known:
                self.paths.append(path)
                self.listbox.insert('end', str(path))
                known.add(str(path))
        self.status.set(f'{len(self.paths)} file(s) selected')
        if skipped:
            self._append_log(f'Skipped {skipped} item(s) (only existing .csv files accepted).')

    def _add(self):
        selected = filedialog.askopenfilenames(title='Select acquisition CSV files', filetypes=[('CSV files', '*.csv'), ('All files', '*.*')])
        self._add_paths(selected)

    def _on_drop(self, event):
        # Tk splitlist handles quoted/braced paths containing spaces.
        self._add_paths(self.tk.splitlist(event.data))

    def _remove(self):
        for index in reversed(self.listbox.curselection()):
            self.listbox.delete(index)
            del self.paths[index]
        self.status.set(f'{len(self.paths)} file(s) selected')

    def _clear(self):
        self.paths.clear()
        self.listbox.delete(0, 'end')
        self.status.set('Ready')

    def _browse_output(self):
        name = filedialog.asksaveasfilename(title='Select output Excel workbook', defaultextension='.xlsx',
                                            filetypes=[('Excel workbook', '*.xlsx')], initialfile=Path(self.output.get()).name)
        if name:
            self.output.set(name)

    def _append_log(self, text):
        self.log.configure(state='normal')
        self.log.insert('end', text + '\n')
        self.log.see('end')
        self.log.configure(state='disabled')

    def _convert(self):
        if make_workbook is None:
            messagebox.showerror('Missing parser', f'Place pocket_csv_to_excel.py beside this GUI.\n\n{IMPORT_ERROR}')
            return
        if not self.paths:
            messagebox.showwarning('No input', 'Add at least one acquisition CSV file.')
            return
        missing = [str(p) for p in self.paths if not p.is_file()]
        if missing:
            messagebox.showerror('Missing input', '\n'.join(missing[:5]))
            return
        output_text = self.output.get().strip()
        if not output_text:
            messagebox.showwarning('No output', 'Select an output Excel workbook.')
            return
        output = Path(output_text).expanduser().resolve()
        if output.suffix.lower() != '.xlsx':
            messagebox.showerror('Invalid output', 'Output file must have the .xlsx extension.')
            return
        if not output.parent.is_dir():
            messagebox.showerror('Invalid folder', f'Output folder does not exist:\n{output.parent}')
            return
        if output.exists() and not messagebox.askyesno('Overwrite workbook?', f'{output}\n\nalready exists. Overwrite it?'):
            return
        self.convert_button.configure(state='disabled')
        self.progress.start(12)
        self.status.set('Converting…')
        self._append_log(f'Converting {len(self.paths)} CSV file(s) to {output}')
        threading.Thread(target=self._worker, args=(list(self.paths), output), daemon=True).start()

    def _worker(self, paths, output):
        try:
            count = make_workbook(paths, output)
            self.events.put(('ok', output, count))
        except Exception as exc:
            self.events.put(('error', str(exc)))

    def _poll(self):
        try:
            while True:
                event = self.events.get_nowait()
                self.progress.stop()
                self.convert_button.configure(state='normal')
                if event[0] == 'ok':
                    _, output, count = event
                    self.status.set('Completed')
                    self._append_log(f'Created {output} with {count} signal chart sheets.')
                    messagebox.showinfo('Excel workbook created', f'{output}\n\n{count} signal chart sheets created.')
                else:
                    self.status.set('Failed')
                    self._append_log('ERROR: ' + event[1])
                    messagebox.showerror('Conversion failed', event[1])
        except queue.Empty:
            pass
        self.after(100, self._poll)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Convert PocketSDR acquisition CSV files to an Excel chart workbook. '
                    'Use -gui to open the optional drag-and-drop interface.')
    parser.add_argument('csv', nargs='*', type=Path, help='Input acquisition CSV file(s)')
    parser.add_argument('-o', '--output', type=Path,
                        help='Output .xlsx file (default: pocket_acquisition_charts.xlsx)')
    parser.add_argument('-gui', '--gui', action='store_true', help='Launch the graphical interface')
    parser.add_argument('-y', '--overwrite', action='store_true',
                        help='Overwrite an existing output workbook without prompting (CLI mode)')
    args = parser.parse_args(argv)

    if args.gui:
        app = ConverterGUI()
        if args.csv:
            app._add_paths(args.csv)
        if args.output is not None:
            app.output.set(str(args.output))
        app.mainloop()
        return 0

    if make_workbook is None:
        parser.exit(2, f'Cannot import pocket_csv_to_excel.py: {IMPORT_ERROR}\n')
    if not args.csv:
        parser.error('provide at least one CSV file, or use -gui')
    inputs = [p.expanduser().resolve() for p in args.csv]
    for path in inputs:
        if not path.is_file() or path.suffix.lower() != '.csv':
            parser.error(f'input must be an existing CSV file: {path}')

    output = (args.output or Path('pocket_acquisition_charts.xlsx')).expanduser().resolve()
    if output.suffix.lower() != '.xlsx':
        parser.error('output must have an .xlsx extension')
    if not output.parent.is_dir():
        parser.error(f'output directory does not exist: {output.parent}')
    if output.exists() and not args.overwrite:
        parser.error(f'output already exists: {output} (use --overwrite to replace it)')

    try:
        count = make_workbook(inputs, output)
    except Exception as exc:
        parser.exit(1, f'Conversion failed: {exc}\n')
    print(f'Created {output} with {count} signal chart sheets.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
