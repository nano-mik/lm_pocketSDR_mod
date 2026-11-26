#!/usr/bin/env python3
"""Standalone PocketSDR CSV-to-Excel converter: CLI by default, GUI with -gui.

All Excel parsing, chart generation, reconciliation, batch conversion, and
Tkinter GUI behavior are implemented in this single file.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from openpyxl import Workbook, load_workbook
from openpyxl.chart import LineChart, Reference
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter
import os
import queue
import sys
import tempfile
import threading
from statistics import mean, median, pstdev
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

# Optional drag-and-drop dependency installed outside the default Python path.
local_gui_lib = Path.home() / '.local/lib/pocket_gui'
if local_gui_lib.is_dir() and str(local_gui_lib) not in sys.path:
    sys.path.insert(0, str(local_gui_lib))

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    DND_AVAILABLE = True
except ImportError:
    TkinterDnD = None
    DND_AVAILABLE = False

SECTIONS = ('SUMMARY', 'CODE_OFFSET_CORRELATIONS', 'DOPPLER_CORRELATIONS')
DARK = '17324D'
BLUE = '236B9A'
IMPORT_GREEN = '137445'
REVIEW_ORANGE = 'FFF1DA'
REVIEW_RED = 'FCE5E5'


def read_acquisition(path):
    metadata = {}
    sections = {}
    current = None
    header = None
    with path.open('r', encoding='utf-8-sig', newline='') as handle:
        for raw in handle:
            if raw.startswith('#'):
                k, sep, v = raw[1:].strip().partition(':')
                if sep:
                    metadata[k.strip()] = v.strip()
                continue
            row = next(csv.reader([raw]))
            if not row or not any(x.strip() for x in row):
                continue
            if len(row) == 1 and row[0].strip('[]') in SECTIONS and row[0].startswith('['):
                current = row[0].strip('[]')
                sections[current] = []
                header = None
                continue
            if current is None:
                raise ValueError(f'{path}: data before section marker: {row[:3]}')
            if header is None:
                header = row
                continue
            if len(row) != len(header):
                raise ValueError(f'{path}: malformed row in [{current}]')
            record = dict(zip(header, row))
            for key, value in record.items():
                if key in ('code_type',):
                    continue
                try:
                    record[key] = float(value) if ('.' in value or 'e' in value.lower()) else int(value)
                except (ValueError, AttributeError):
                    pass
            sections[current].append(record)
    missing = set(SECTIONS) - set(sections)
    if missing:
        raise ValueError(f'{path}: missing sections {sorted(missing)}')
    return metadata, sections



class ReconciliationList(list):
    """Reconciliation entries with their original TXT source retained."""
    def __init__(self, entries, source):
        super().__init__(entries)
        self.source = str(Path(source).expanduser().resolve())


RECONCILIATION_SECTIONS = {
    'A': 'clear_filename_error',
    'B': 'incomplete_filename',
    'C': 'tx_rx_power_disagreement_review',
    'D': 'unresolved_review',
}


def read_reconciliation(path):
    """Read the uploaded A-D TX/RX filename reconciliation checklist unchanged."""
    entries = []
    section = None
    entry = None
    for raw in Path(path).expanduser().read_text(encoding='utf-8-sig').splitlines():
        line = raw.strip()
        heading_match = re.match(r'^([A-D])\.\s+.+?\s+--', line)
        if heading_match:
            if entry is not None:
                entries.append(entry)
                entry = None
            section = heading_match.group(1)
            continue
        match = re.match(r'^\d+\.\s+Workbook row\s+(\d+)\s*\|\s*TX:\s*(.*?)\s*\|\s*RX:\s*(.*)$', line)
        if match and section:
            if entry is not None:
                entries.append(entry)
            entry = {'status': RECONCILIATION_SECTIONS[section],
                     'workbook_row': match.group(1),
                     'tx_log_reference': match.group(2),
                     'rx_log_reference': match.group(3)}
            continue
        if line.startswith('OTHER RECONCILIATION NOTES'):
            if entry is not None:
                entries.append(entry)
                entry = None
            section = None
            continue
        if entry is None:
            continue
        for label, key in [('Original:', 'original_filename'), ('Proposed:', 'proposed_filename'),
                           ('RX path:', 'rx_path'), ('TX ref:', 'tx_reference'),
                           ('Reason:', 'reason')]:
            if line.startswith(label):
                entry[key] = line[len(label):].strip()
                break
    if entry is not None:
        entries.append(entry)
    if not entries:
        raise ValueError(f'No A-D reconciliation entries found in {path}')
    for entry in entries:
        if not entry.get('original_filename') or not entry.get('tx_reference'):
            raise ValueError(f'Incomplete reconciliation entry at workbook row {entry["workbook_row"]}')
        parts = [part.strip() for part in entry['tx_reference'].split('|')]
        if len(parts) >= 4:
            entry['tx_rf_mhz'] = parts[0].removesuffix(' MHz').strip()
            entry['tx_watermark'] = parts[1]
            entry['tx_power_category'] = parts[2]
            eirp = re.match(r'EIRP\s*([+-]?\d+(?:\.\d+)?)\s*dBm', parts[3])
            entry['tx_eirp_dbm'] = float(eirp.group(1)) if eirp else parts[3]
    return ReconciliationList(entries, path)


def matching_reconciliation(metadata, csv_path, entries):
    """Match the original RX filename, never the proposed rename."""
    if entries is None:
        return None
    recording = metadata.get('recording_file', '').strip()
    if recording:
        name = Path(recording).name
    else:
        # CSV is named after raw RX capture; do not make this a general TX inference.
        name = Path(csv_path).stem + '.c64'
    candidates = [row for row in entries if Path(row['original_filename']).name == name]
    if not candidates:
        # Storage filesystems may replace the RX gain separator G: with G_.
        normalized = normalize_rx_filename(name)
        candidates = [row for row in entries
                      if normalize_rx_filename(row['original_filename']) == normalized]
    if len(candidates) > 1 and recording:
        # Original machine paths can differ: use exact paths only when they match.
        exact = [row for row in candidates if row.get('rx_path') == recording]
        if len(exact) == 1:
            return exact[0]
    if len(candidates) > 1:
        raise ValueError(f'Ambiguous reconciliation for original filename {name!r}; check duplicate entries')
    return candidates[0] if candidates else None


def reconciliation_fields(entry, enabled):
    """A missing entry must not be interpreted as a verified filename."""
    if not enabled:
        return {'reconciliation_status': 'not_provided'}
    if entry is None:
        return {'reconciliation_status': 'not_listed'}
    result = {'reconciliation_status': entry['status'],
              'reconciliation_workbook_row': entry['workbook_row'],
              'reconciliation_original_filename': entry.get('original_filename', ''),
              'reconciliation_proposed_filename': entry.get('proposed_filename', ''),
              'reconciliation_rx_path': entry.get('rx_path', ''),
              'reconciliation_tx_log_reference': entry.get('tx_log_reference', ''),
              'reconciliation_rx_log_reference': entry.get('rx_log_reference', ''),
              'tx_reference': entry.get('tx_reference', ''),
              'tx_rf_mhz': entry.get('tx_rf_mhz', ''),
              'tx_watermark': entry.get('tx_watermark', ''),
              'tx_power_category': entry.get('tx_power_category', ''),
              'tx_eirp_dbm': entry.get('tx_eirp_dbm', ''),
              'reconciliation_remark': entry.get('reason', ''),
              'tx_evidence_note': ('TX-log reference, not independently verified IQ waveform content. '
                                   'Review is required for C/D status.'),
              'filename_action': 'No files renamed; original RX filename preserved'}
    return result


# Column names are taken directly from the uploaded reconciliation workbook.
TXRX_COLUMNS = {
    'TX start (+02:00)': 'tx_start',
    'TX log': 'tx_log',
    'TX line': 'tx_log_line',
    'TX input file': 'tx_input_file',
    'TX watermark': 'tx_watermark',
    'TX reference point': 'tx_power_category',
    'TX RF MHz': 'tx_rf_mhz',
    'TX LO MHz': 'tx_lo_mhz',
    'TX IF MHz': 'tx_if_mhz',
    'TX output dBm': 'tx_output_dbm',
    'TX UHD gain dB': 'tx_uhd_gain_db',
    'TX cable loss dB': 'tx_cable_loss_db',
    'TX added gain dB': 'tx_added_gain_db',
    'TX EIRP dBm': 'tx_eirp_dbm',
    'TX repetitions': 'tx_repetitions',
    'TX sample rate sps': 'tx_sample_rate_sps',
    'TX samples/copy': 'tx_samples_per_copy',
    'TX total samples': 'tx_total_samples',
    'TX planned s': 'tx_planned_s',
    'TX actual s': 'tx_actual_s',
    'TX result': 'tx_result',
    'TX configuration': 'tx_configuration',
    'RX start (+02:00)': 'rx_start',
    'RX log': 'rx_log',
    'RX line': 'rx_log_line',
    'RX file': 'rx_file',
    'RX RF/LO Hz': 'rx_rf_lo_hz',
    'RX RF gain dB': 'rx_rf_gain_db',
    'RX bias tee': 'rx_bias_tee',
    'RX watermark': 'rx_watermark',
    'RX power': 'rx_power_category',
    'RX requested s': 'rx_requested_s',
    'RX sample rate sps': 'rx_sample_rate_sps',
    'RX actual s': 'rx_actual_s',
    'RX result': 'rx_result',
    'RX samples': 'rx_samples',
    'RX bytes': 'rx_bytes',
    'Overlap s': 'txrx_overlap_s',
    'Review notes': 'txrx_review_notes',
}


def original_basename(value):
    """Match RX source labels, including paths from another machine."""
    return str(value or '').replace('\\', '/').rsplit('/', 1)[-1]


def normalize_rx_filename(value):
    """Allow G:30.0dB / G_30.0dB storage naming differences only."""
    name = original_basename(value)
    return re.sub(r'(_G)[:_](?=\d+(?:\.\d+)?dB(?:_|\.))', r'\1_', name)


class TxRxIndex:
    def __init__(self, path, records):
        self.source = str(Path(path).expanduser().resolve())
        self.by_filename = defaultdict(list)
        self.by_stem = defaultdict(list)
        self.by_normalized_filename = defaultdict(list)
        self.by_normalized_stem = defaultdict(list)
        for record in records:
            name = original_basename(record['rx_file'])
            if name:
                self.by_filename[name].append(record)
                self.by_stem[Path(name).stem].append(record)
                normalized = normalize_rx_filename(name)
                self.by_normalized_filename[normalized].append(record)
                self.by_normalized_stem[Path(normalized).stem].append(record)


def read_txrx_workbook(path):
    """Read the user-supplied TX RX Matches sheet once for the whole batch."""
    source = Path(path).expanduser().resolve()
    workbook = load_workbook(source, read_only=False, data_only=True)
    try:
        if 'TX RX Matches' not in workbook:
            raise ValueError(f'{source}: missing TX RX Matches worksheet')
        ws = workbook['TX RX Matches']
        header_row = None
        header = {}
        for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 20), values_only=False):
            names = {str(c.value).strip(): c.column - 1
                     for c in row if c.value is not None}
            if {'Match status', 'RX file', 'TX watermark', 'TX EIRP dBm'} <= set(names):
                header_row, header = row[0].row, names
                break
        if header_row is None:
            raise ValueError(f'{source}: cannot find required TX/RX column headers')
        records = []
        for row in ws.iter_rows(min_row=header_row + 1, values_only=False):
            values = [c.value for c in row]
            def col(name):
                idx = header.get(name)
                return values[idx] if idx is not None and idx < len(values) else None
            rx_file = col('RX file')
            if not rx_file:
                continue  # TX-only rows cannot be associated with any RX capture.
            status = col('Match status')
            fields = {}
            for name, key in TXRX_COLUMNS.items():
                value = col(name)
                if value is not None:
                    fields[key] = value.isoformat(sep=' ') if hasattr(value, 'isoformat') else value
            records.append({'rx_file': str(rx_file), 'status': str(status or '').strip(),
                            'workbook_row': row[0].row, 'fields': fields})
    finally:
        workbook.close()
    return TxRxIndex(source, records)


def txrx_fields(metadata, csv_path, txrx):
    """Never derive TX parameters from RX filename tags or an ambiguous match."""
    if txrx is None:
        return {'txrx_match_status': 'not_provided'}
    recording = str(metadata.get('recording_file', '') or '').strip()
    name = original_basename(recording).strip().strip('\"\'')
    csv_stem = Path(csv_path).stem
    candidates = txrx.by_filename.get(name, []) if name else []
    method = 'original_rx_filename' if name else 'csv_stem_fallback'
    if not candidates and name:
        # Keep matching when the metadata says .csv instead of .c64 (or other extension).
        candidates = txrx.by_stem.get(Path(name).stem, [])
        if candidates:
            method = 'recording_stem_fallback'
    if not candidates and name:
        # Some storage transfers replace only the RX gain separator G: with G_.
        normalized = normalize_rx_filename(name)
        candidates = txrx.by_normalized_filename.get(normalized, [])
        if candidates:
            method = 'normalized_rx_filename'
        else:
            candidates = txrx.by_normalized_stem.get(Path(normalized).stem, [])
            if candidates:
                method = 'normalized_recording_stem'
    if not candidates:
        # The original path in acquisition metadata may be stale or mislabeled.
        # Batch CSV output names are normally derived from the RX recording filename.
        candidates = txrx.by_stem.get(csv_stem, [])
        if candidates:
            method = 'csv_stem_fallback'
        else:
            candidates = txrx.by_normalized_stem.get(
                normalize_rx_filename(csv_stem), [])
            if candidates:
                method = 'normalized_csv_stem_fallback'
    if len(candidates) > 1 and recording:
        exact = [item for item in candidates if item['rx_file'] == recording]
        if len(exact) == 1:
            candidates, method = exact, 'exact_rx_path'
    result = {'txrx_source_workbook': txrx.source,
              'txrx_match_method': method,
              'txrx_lookup_recording_basename': name,
              'txrx_lookup_csv_stem': csv_stem,
              'txrx_original_recording': recording or Path(csv_path).name,
              'txrx_evidence_note': 'TX/RX log association; actual IQ waveform content not independently verified.'}
    if not candidates:
        result['txrx_match_status'] = 'not_found'
        return result
    if len(candidates) != 1:
        result['txrx_match_status'] = 'ambiguous'
        result['txrx_candidate_rows'] = ', '.join(str(r['workbook_row']) for r in candidates)
        return result
    record = candidates[0]
    result['txrx_workbook_row'] = record['workbook_row']
    status = record['status'].strip().lower().replace(' ', '_')
    result['txrx_match_status'] = status if status in ('matched', 'rx_only') else 'unknown_status'
    for key, value in record['fields'].items():
        if key.startswith('tx_') and status != 'matched':
            continue  # RX-only rows have no verified matching TX event.
        result[key] = value
    return result

def heading(ws, headers):
    ws.append(headers)
    for cell in ws[1]:
        cell.fill = PatternFill('solid', fgColor=DARK)
        cell.font = Font(color='FFFFFF', bold=True)
        cell.alignment = Alignment(wrap_text=True)
    ws.freeze_panes = 'A2'


def column_widths(ws, widths):
    for i, width in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = width


def chart(ws, x_col, y_col, last_row, anchor, title, x_title):
    obj = LineChart()
    obj.title = title
    obj.style = 13
    obj.y_axis.title = 'Correlation power'
    obj.x_axis.title = x_title
    obj.height = 9
    obj.width = 18
    obj.legend = None
    obj.add_data(Reference(ws, min_col=y_col, min_row=1, max_row=last_row), titles_from_data=True)
    obj.set_categories(Reference(ws, min_col=x_col, min_row=2, max_row=last_row))
    ws.add_chart(obj, anchor)


def make_workbook(paths, output, reconciliation=None, txrx=None):
    if reconciliation is not None and not isinstance(reconciliation, list):
        reconciliation = read_reconciliation(reconciliation)
    if txrx is not None and not isinstance(txrx, TxRxIndex):
        txrx = read_txrx_workbook(txrx)
    wb = Workbook()
    overview = wb.active
    overview.title = 'Summary'
    summary_columns = ['source_csv', 'recording_file', 'job_id', 'code_type', 'code_id',
                       'time_offset_ms', 'integration_time_ms', 'correlation_power',
                       'z_score', 'background_mean', 'background_std', 'code_offset_ms',
                       'doppler_hz', 'doppler_bin_hz', 'chart_sheet',
                       'reconciliation_status', 'tx_rf_mhz', 'tx_watermark',
                       'tx_power_category', 'tx_eirp_dbm', 'reconciliation_remark',
                       'reconciliation_workbook_row', 'txrx_match_status',
                       'txrx_workbook_row', 'txrx_match_method', 'tx_log',
                       'tx_log_line', 'tx_input_file', 'tx_lo_mhz', 'tx_if_mhz',
                       'tx_output_dbm', 'tx_uhd_gain_db', 'tx_cable_loss_db',
                       'tx_added_gain_db', 'txrx_review_notes', 'rx_rf_gain_db',
                       'rx_watermark', 'rx_power_category']
    heading(overview, summary_columns)
    column_widths(overview, [29, 40, 10, 13, 10, 18, 20, 19, 12, 19, 18, 18,
                             16, 17, 25, 32, 17, 17, 19, 17, 80, 24] +
                             [22, 19, 24, 27, 16, 62, 15, 15, 17, 17, 17,
                              17, 72, 20, 17, 19])
    info = wb.create_sheet('Metadata')
    heading(info, ['source_csv', 'key', 'value'])
    column_widths(info, [36, 29, 85])
    seen_names = {'Summary', 'Metadata'}
    count = 0
    for path in paths:
        meta, sections = read_acquisition(path)
        entry = matching_reconciliation(meta, path, reconciliation)
        fields = reconciliation_fields(entry, reconciliation is not None)
        tx_fields = txrx_fields(meta, path, txrx)
        if reconciliation is not None:
            meta['reconciliation_source'] = getattr(reconciliation, 'source', 'supplied reconciliation text')
        # When the full workbook is available, the TXT contributes only
        # correction/review remarks, not an alternative set of TX parameters.
        if txrx is not None:
            fields = {k: v for k, v in fields.items() if not k.startswith('tx_')}
            if entry is not None:
                fields['reconciliation_txt_tx_reference'] = entry.get('tx_reference', '')
        meta.update(fields)
        meta.update(tx_fields)
        for key, value in meta.items():
            info.append([str(path), key, value])
            if key.startswith(('tx_', 'rx_', 'txrx_')):
                info.cell(info.max_row, 3).font = Font(color=IMPORT_GREEN)
            if key in {'reconciliation_remark', 'tx_evidence_note'}:
                info.cell(info.max_row, 3).alignment = Alignment(wrap_text=True, vertical='top')
        by_type = defaultdict(lambda: {'code': [], 'doppler': []})
        for section, key in [('CODE_OFFSET_CORRELATIONS', 'code'), ('DOPPLER_CORRELATIONS', 'doppler')]:
            for record in sections[section]:
                ident = (record['job_id'], record['code_type'], record['code_id'])
                by_type[ident][key].append(record)
        for summary in sections['SUMMARY']:
            ident = (summary['job_id'], summary['code_type'], summary['code_id'])
            curves = by_type.get(ident, {})
            code = curves.get('code', [])
            dop = curves.get('doppler', [])
            if not code or not dop:
                raise ValueError(f'{path}: missing correlation curve for {ident}')
            count += 1
            base = f'{path.stem[:10]}_{summary["job_id"]}_{summary["code_type"][:3]}{summary["code_id"]}'
            name = base[:31]
            n = 2
            while name in seen_names:
                suffix = f'_{n}'
                name = base[:31-len(suffix)] + suffix
                n += 1
            seen_names.add(name)
            ws = wb.create_sheet(name)
            heading(ws, ['Code offset (ms)', 'Correlation power', '', 'Doppler (Hz)', 'Correlation power'])
            column_widths(ws, [22, 22, 4, 20, 22, 3])
            for i in range(max(len(code), len(dop))):
                c = code[i] if i < len(code) else {}
                d = dop[i] if i < len(dop) else {}
                ws.append([c.get('code_offset_ms'), c.get('correlation_power'), None,
                           d.get('doppler_hz'), d.get('correlation_power')])
            chart(ws, 1, 2, len(code) + 1, 'G2', 'Code-offset correlation', 'Code offset (ms)')
            chart(ws, 4, 5, len(dop) + 1, 'G21', 'Doppler correlation', 'Doppler (Hz)')
            overview_row = {'source_csv': path.name,
                            'recording_file': meta.get('recording_file', ''),
                            'chart_sheet': name, **summary, **fields, **tx_fields}
            overview.append([overview_row.get(key, '') for key in summary_columns])
            cell = overview.cell(overview.max_row, 15)
            cell.hyperlink = f"#'{name}'!A1"
            cell.style = 'Hyperlink'
            status_cell = overview.cell(overview.max_row, 16)
            if fields.get('reconciliation_status') in ('unresolved_review', 'tx_rx_power_disagreement_review'):
                status_cell.fill = PatternFill('solid', fgColor=REVIEW_RED)
            elif fields.get('reconciliation_status') in ('clear_filename_error', 'incomplete_filename'):
                status_cell.fill = PatternFill('solid', fgColor=REVIEW_ORANGE)
            for col in (17, 18, 19, 20, 23, 24, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38):
                target_cell = overview.cell(overview.max_row, col)
                if target_cell.value is not None:
                    target_cell.font = Font(color=IMPORT_GREEN)
            match_cell = overview.cell(overview.max_row, summary_columns.index('txrx_match_status') + 1)
            if match_cell.value in ('ambiguous', 'rx_only', 'not_found', 'unknown_status'):
                match_cell.fill = PatternFill('solid', fgColor=REVIEW_RED)
    if not count:
        raise ValueError('No acquisition summary rows found')
    overview.auto_filter.ref = overview.dimensions
    overview.sheet_view.showGridLines = False
    info.sheet_view.showGridLines = False
    wb.save(output)
    return count


def discover_csv_files(input_root):
    """Discover acquisition CSVs recursively, ignoring all other extensions."""
    root = Path(input_root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f'Input root is not a directory: {root}')
    return sorted((p.resolve() for p in root.rglob('*')
                   if p.is_file() and p.suffix.lower() == '.csv'
                   and p.name.lower() != 'batch_summary.csv'),
                  key=lambda p: str(p).casefold())


def read_csv_metadata(path):
    """Read only the acquisition CSV header, without loading correlation curves."""
    metadata = {}
    with Path(path).open('r', encoding='utf-8-sig') as handle:
        for line in handle:
            if not line.startswith('#'):
                break
            key, sep, value = line[1:].strip().partition(':')
            if sep:
                metadata[key.strip()] = value.strip()
    return metadata


def rf_output_folder(source, txrx):
    """Only a log-matched TX event can assign the authoritative RF frequency."""
    if txrx is None:
        return 'RF_UNKNOWN'
    fields = txrx_fields(read_csv_metadata(source), source, txrx)
    if fields.get('txrx_match_status') != 'matched':
        return 'RF_UNKNOWN'
    try:
        value = Decimal(str(fields.get('tx_rf_mhz', '')))
    except (InvalidOperation, ValueError):
        return 'RF_UNKNOWN'
    if not value.is_finite() or value <= 0:
        return 'RF_UNKNOWN'
    return 'RF_' + format(value.normalize(), 'f') + 'MHz'


def read_csv_summary(path):
    """Read acquisition summary rows without loading the much larger correlation curves."""
    metadata = {}
    rows = []
    with Path(path).open('r', encoding='utf-8-sig', newline='') as handle:
        for line in handle:
            if line.startswith('#'):
                key, sep, value = line[1:].strip().partition(':')
                if sep:
                    metadata[key.strip()] = value.strip()
            elif line.strip() == '[SUMMARY]':
                header = next(csv.reader([next(handle)]))
                for raw in handle:
                    if raw.startswith('['):
                        break
                    row = next(csv.reader([raw]))
                    if row and any(item.strip() for item in row):
                        if len(row) != len(header):
                            raise ValueError(f'{path}: invalid [SUMMARY] row')
                        record = dict(zip(header, row))
                        for key, value in record.items():
                            if key != 'code_type':
                                try:
                                    record[key] = float(value) if '.' in value or 'e' in value.lower() else int(value)
                                except (ValueError, AttributeError):
                                    pass
                        rows.append(record)
                break
    if not rows:
        raise ValueError(f'{path}: no acquisition [SUMMARY] records')
    return metadata, rows


RUN_ELIGIBLE = {'SUCCESS', 'SKIPPED_EXISTING'}
COMPARISON_DIMENSIONS = (
    'rf_mhz', 'tx_watermark', 'tx_power_category', 'tx_eirp_dbm',
    'integration_time_ms', 'time_offset_ms', 'code_type', 'code_id',
    'txrx_match_status', 'acquisition_run_ids', 'recording_file',
)
COMPARISON_METRICS = (
    'z_score', 'correlation_power', 'doppler_hz', 'code_offset_ms',
    'background_mean', 'background_std',
)
COMPARISON_AGGREGATIONS = ('mean', 'median', 'min', 'max', 'stdev', 'count')


def scan_run_histories(root):
    """Read all acquisition batch_summary.csv instances beneath root.

    A run's identity includes its summary location; run IDs alone may collide
    if independently copied or generated in separate output roots.
    """
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f'Input root is not a directory: {root}')
    histories = {}
    warnings = []
    for summary in sorted(root.rglob('batch_summary.csv')):
        try:
            with summary.open(newline='', encoding='utf-8-sig') as handle:
                reader = csv.DictReader(handle)
                required = {'run_id', 'output', 'status'}
                if not required.issubset(set(reader.fieldnames or [])):
                    warnings.append(f'Invalid history columns: {summary}')
                    continue
                for row in reader:
                    run_id = str(row.get('run_id') or '').strip()
                    if not run_id:
                        continue
                    key = str(summary.resolve()) + '::' + run_id
                    run = histories.setdefault(key, {'id': run_id, 'summary': summary.resolve(),
                                    'outputs': set(), 'eligible': 0, 'failed': 0,
                                    'missing': 0, 'latest': '', 'total': 0})
                    run['total'] += 1
                    started = str(row.get('started') or '')
                    if started > run['latest']:
                        run['latest'] = started
                    if str(row.get('status') or '').strip().upper() not in RUN_ELIGIBLE:
                        run['failed'] += 1
                        continue
                    output_text = str(row.get('output') or '').strip()
                    if not output_text:
                        run['missing'] += 1
                        continue
                    output = Path(output_text).expanduser()
                    if not output.is_absolute():
                        output = summary.parent / output
                    output = output.resolve()
                    if not output.is_relative_to(root) or output.suffix.lower() != '.csv' or not output.is_file():
                        run['missing'] += 1
                        continue
                    run['outputs'].add(output)
                    run['eligible'] += 1
        except (OSError, csv.Error) as exc:
            warnings.append(f'Cannot read {summary}: {exc}')
    return histories, warnings


def files_for_runs(histories, selected_keys):
    """Return one copy of each available CSV, with its contributing run IDs."""
    sources = {}
    for key in selected_keys:
        run = histories.get(key)
        if run:
            for output in run['outputs']:
                sources.setdefault(output, set()).add(run['id'])
    return {source: ', '.join(sorted(run_ids)) for source, run_ids in sources.items()}


def parse_comparison_spec(group_by='', metric='z_score', aggregation='mean', filters=''):
    """Validate a lightweight, Excel-friendly configurable group/filter query."""
    groups = [x.strip() for x in group_by.split(',') if x.strip()]
    if not groups or len(groups) != len(set(groups)) or any(x not in COMPARISON_DIMENSIONS for x in groups):
        raise ValueError('Group-by requires unique column keys from: ' + ', '.join(COMPARISON_DIMENSIONS))
    if metric not in COMPARISON_METRICS or aggregation not in COMPARISON_AGGREGATIONS:
        raise ValueError('Invalid comparison metric or aggregation')
    clauses = {}
    for part in filter(None, (x.strip() for x in filters.split(';'))):
        name, sep, values = part.partition('=')
        name = name.strip()
        if not sep or name not in COMPARISON_DIMENSIONS + COMPARISON_METRICS:
            raise ValueError(f'Invalid comparison filter {part!r}. Use field=value1|value2.')
        choices = [x.strip() for x in values.split('|') if x.strip()]
        if not choices:
            raise ValueError(f'Empty filter values for {name}')
        clauses[name] = choices
    return {'group_by': groups, 'metric': metric, 'aggregation': aggregation,
            'filters': clauses, 'filters_text': filters}


def _comparison_rows(ws, columns, spec):
    """Aggregate normalized master-table rows without requiring Excel macros."""
    headers = [name for name, label in columns]
    collected = defaultdict(list)
    for values in ws.iter_rows(min_row=2, values_only=True):
        data = dict(zip(headers, values))
        if any(str(data.get(key, '') if data.get(key) is not None else '').casefold() not in
               {x.casefold() for x in choices} for key, choices in spec['filters'].items()):
            continue
        value = data.get(spec['metric'])
        if value is None or value == '':
            continue
        try:
            metric_value = float(value)
        except (ValueError, TypeError):
            continue
        group = tuple('' if data.get(key) is None else data[key] for key in spec['group_by'])
        collected[group].append(metric_value)
    output = []
    for key, measurements in collected.items():
        mode = spec['aggregation']
        aggregate = {'mean': lambda: mean(measurements),
                     'median': lambda: median(measurements),
                     'min': lambda: min(measurements),
                     'max': lambda: max(measurements),
                     'stdev': lambda: pstdev(measurements) if len(measurements) >= 2 else 0,
                     'count': lambda: len(measurements)}[mode]()
        output.append((*key, len(measurements), aggregate))
    return sorted(output, key=lambda x: tuple(str(v) for v in x[:-2]))


def add_custom_comparison(wb, master, columns, spec):
    ws = wb.create_sheet('Custom Comparison')
    ws.append(['Custom comparison of selected acquisition results'])
    ws['A1'].font = Font(size=14, bold=True, color=DARK)
    ws.append(['Group by', ', '.join(spec['group_by'])])
    ws.append(['Metric', spec['metric']])
    ws.append(['Aggregation', spec['aggregation']])
    ws.append(['Filters', spec['filters_text'] or '(none)'])
    ws.append(['Rows are grouped after applying all filters; repeated measurements are counted.'])
    ws.append([])
    headers = [next(label for key, label in columns if key == group) for group in spec['group_by']]
    headers += ['Number of results', spec['aggregation'] + ' ' + spec['metric']]
    header_row = 8
    ws.append(headers)
    for cell in ws[header_row]:
        cell.fill = PatternFill('solid', fgColor=DARK)
        cell.font = Font(color='FFFFFF', bold=True)
    rows = _comparison_rows(master, columns, spec)
    for row in rows:
        ws.append(row)
    for i in range(1, len(headers)+1):
        ws.column_dimensions[get_column_letter(i)].width = 26
    ws.column_dimensions['B'].width = 40
    ws['E5'].alignment = Alignment(wrap_text=True)
    ws.freeze_panes = 'A9'
    ws.sheet_view.showGridLines = False
    if rows:
        ws.auto_filter.ref = f'A{header_row}:{get_column_letter(len(headers))}{ws.max_row}'
        if len(rows) <= 50:
            # Concatenate all grouping fields for multi-dimension chart labels.
            # Keep this helper column beyond the filtered data table.
            label_col = len(headers) + 1
            ws.cell(header_row, label_col, 'Chart category')
            for row_no, row in enumerate(rows, header_row + 1):
                ws.cell(row_no, label_col, ' / '.join(f'{name}={value}'
                        for name, value in zip(spec['group_by'], row)))
            ws.column_dimensions[get_column_letter(label_col)].hidden = True
            chart_obj = LineChart()
            chart_obj.title = f"{spec['aggregation']} {spec['metric']} by {', '.join(spec['group_by'])}"
            chart_obj.y_axis.title = spec['metric']
            chart_obj.x_axis.title = 'Selected comparison dimensions'
            chart_obj.add_data(Reference(ws, min_col=len(headers), min_row=header_row,
                                         max_row=header_row + len(rows)), titles_from_data=True)
            chart_obj.set_categories(Reference(ws, min_col=label_col, min_row=header_row+1,
                                               max_row=header_row + len(rows)))
            chart_obj.width, chart_obj.height = 19, 9
            ws.add_chart(chart_obj, f'{get_column_letter(label_col+2)}8')
    return len(rows)


def write_master_summary(plan, successes, output, reconciliation=None, txrx=None,
                         source_runs=None, comparison=None):
    """Aggregate each successful CSV's [SUMMARY] data for cross-condition comparison."""
    successful = set(successes)
    wb = Workbook()
    ws = wb.active
    ws.title = 'Acquisition Summary'
    columns = [
        ('rf_mhz', 'TX RF MHz (log-confirmed)'),
        ('tx_watermark', 'TX watermark (log-confirmed)'),
        ('tx_power_category', 'TX power level'),
        ('tx_eirp_dbm', 'TX EIRP dBm'),
        ('integration_time_ms', 'Tint ms'),
        ('time_offset_ms', 'Toff ms'),
        ('code_type', 'Code type evaluated'),
        ('code_id', 'Code ID'),
        ('correlation_power', 'Correlation power'),
        ('z_score', 'Z-score'),
        ('background_mean', 'Background mean'),
        ('background_std', 'Background std'),
        ('code_offset_ms', 'Code offset ms'),
        ('doppler_hz', 'Doppler Hz'),
        ('doppler_bin_hz', 'Doppler bin Hz'),
        ('txrx_match_status', 'TX/RX match status'),
        ('txrx_match_method', 'TX/RX matching method'),
        ('txrx_workbook_row', 'TX/RX workbook row'),
        ('reconciliation_status', 'Filename reconciliation'),
        ('recording_file', 'Original recording'),
        ('source_csv', 'Acquisition CSV'),
        ('detail_workbook', 'Detailed Excel workbook'),
        ('acquisition_run_ids', 'Acquisition run IDs'),
    ]
    heading(ws, [label for _, label in columns])
    ws.row_dimensions[1].height = 34
    ws.sheet_view.showGridLines = False
    for index in range(1, len(columns)+1):
        ws.column_dimensions[get_column_letter(index)].width = 20 if index < 20 else 55
    for source, target in plan:
        if target not in successful:
            continue
        metadata, records = read_csv_summary(source)
        fields = txrx_fields(metadata, source, txrx)
        match = fields.get('txrx_match_status') == 'matched'
        recon = matching_reconciliation(metadata, source, reconciliation)
        common = {
            'rf_mhz': fields.get('tx_rf_mhz', '') if match else '',
            'tx_watermark': fields.get('tx_watermark', '') if match else 'UNCONFIRMED',
            'tx_power_category': fields.get('tx_power_category', '') if match else '',
            'tx_eirp_dbm': fields.get('tx_eirp_dbm', '') if match else '',
            'txrx_match_status': fields.get('txrx_match_status', 'not_provided'),
            'txrx_match_method': fields.get('txrx_match_method', ''),
            'txrx_workbook_row': fields.get('txrx_workbook_row', ''),
            'reconciliation_status': recon.get('status', '') if recon else '',
            'recording_file': metadata.get('recording_file', ''),
            'source_csv': str(source),
            'detail_workbook': str(target),
            'acquisition_run_ids': (source_runs or {}).get(source, ''),
        }
        for record in records:
            data = {**common, **record}
            ws.append([data.get(key, '') for key, _ in columns])
            detail = ws.cell(ws.max_row, len(columns))
            detail.hyperlink = target.resolve().as_uri()
            detail.style = 'Hyperlink'
            if not match:
                ws.cell(ws.max_row, 2).fill = PatternFill('solid', fgColor=REVIEW_ORANGE)
    if ws.max_row > 1:
        data_table = Table(displayName='AcquisitionResults', ref=ws.dimensions)
        data_table.tableStyleInfo = TableStyleInfo(name='TableStyleMedium2',
            showFirstColumn=False, showLastColumn=False,
            showRowStripes=True, showColumnStripes=False)
        ws.add_table(data_table)
    if comparison:
        add_custom_comparison(wb, ws, columns, comparison)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.master_acq_', suffix='.xlsx', dir=output.parent)
    os.close(fd)
    temp = Path(name)
    try:
        wb.save(temp)
        temp.replace(output)
    finally:
        temp.unlink(missing_ok=True)
    return ws.max_row - 1


def prepare_batch(inputs, output_dir, manifest_name='processed_excel_files.txt',
                  input_root=None, txrx=None):
    """Plan XLSX files; recursive mode segregates by log-confirmed TX RF frequency."""
    output_dir = Path(output_dir).expanduser().resolve()
    root = Path(input_root).expanduser().resolve() if input_root else None
    if root is not None and not root.is_dir():
        raise ValueError(f'Input root is not a directory: {root}')
    if output_dir.exists() and not output_dir.is_dir():
        raise ValueError(f'Output directory is a file: {output_dir}')
    manifest = Path(manifest_name).expanduser()
    if not manifest.is_absolute():
        manifest = output_dir / manifest
    manifest = manifest.resolve()
    if manifest.suffix.lower() != '.txt':
        raise ValueError('Manifest must have a .txt extension')
    if not manifest.parent.is_dir() and manifest.parent != output_dir:
        raise ValueError(f'Manifest parent directory does not exist: {manifest.parent}')

    plan = []
    output_names = set()
    source_paths = set()
    for item in inputs:
        source = Path(item).expanduser().resolve()
        if not source.is_file() or source.suffix.lower() != '.csv':
            raise ValueError(f'Input must be an existing CSV file: {source}')
        if source in source_paths:
            raise ValueError(f'Duplicate input CSV: {source}')
        source_paths.add(source)
        if root is not None:
            try:
                relative = source.relative_to(root)
            except ValueError:
                raise ValueError(f'Input CSV is outside input root: {source}') from None
            target = output_dir / rf_output_folder(source, txrx) / relative.with_suffix('.xlsx')
        else:
            target = output_dir / (source.stem + '.xlsx')
        if str(target).casefold() in output_names:
            raise ValueError(f'Input filenames would produce the same Excel path: {target}')
        output_names.add(str(target).casefold())
        plan.append((source, target))
    if not plan:
        raise ValueError('Select at least one input CSV file')
    if manifest in (target for _, target in plan):
        raise ValueError('Manifest path conflicts with an Excel output file')
    return plan, manifest


def existing_outputs(plan, manifest, master_summary=None):
    return [p for p in [*(target for _, target in plan), manifest,
                        *([Path(master_summary)] if master_summary else [])] if p.exists()]


def convert_batch(plan, manifest, progress=None, reconciliation=None, txrx=None,
                  master_summary=None, source_runs=None, comparison=None, skip_existing=False):
    """Convert independently and optionally build a consolidated acquisition summary."""
    successes = []
    failures = []
    for index, (source, target) in enumerate(plan, start=1):
        temp = None
        try:
            if skip_existing and target.is_file():
                try:
                    dependencies = [source]
                    if txrx is not None:
                        dependencies.append(Path(txrx.source))
                    if reconciliation is not None and getattr(reconciliation, 'source', None):
                        dependencies.append(Path(reconciliation.source))
                    with load_workbook(target, read_only=True) as existing:
                        valid = ('Summary' in existing.sheetnames and 'Metadata' in existing.sheetnames
                                 and target.stat().st_mtime >= max(p.stat().st_mtime for p in dependencies))
                except Exception:
                    valid = False
                if valid:
                    successes.append(target)
                    if progress:
                        progress(index, len(plan), source, target, 0, None)
                    continue
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, filename = tempfile.mkstemp(prefix='.pocket_', suffix='.xlsx', dir=target.parent)
            os.close(fd)
            temp = Path(filename)
            sheets = make_workbook([source], temp, reconciliation=reconciliation, txrx=txrx)
            temp.replace(target)
            successes.append(target)
            if progress:
                progress(index, len(plan), source, target, sheets, None)
        except Exception as exc:
            failures.append((source, str(exc)))
            if progress:
                progress(index, len(plan), source, target, 0, exc)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    # Absolute paths allow a later summary tool to locate all workbooks.
    content = ''.join(str(path.resolve()) + '\n' for path in successes)
    fd, filename = tempfile.mkstemp(prefix='.pocket_manifest_', suffix='.txt', dir=manifest.parent)
    os.close(fd)
    temp_manifest = Path(filename)
    try:
        temp_manifest.write_text(content, encoding='utf-8')
        temp_manifest.replace(manifest)
    finally:
        temp_manifest.unlink(missing_ok=True)
    if master_summary is not None and successes:
        write_master_summary(plan, successes, master_summary, reconciliation=reconciliation,
                             txrx=txrx, source_runs=source_runs, comparison=comparison)
    return successes, failures



DEFAULT_OUTPUT_DIR = Path.cwd() / 'excel_charts'
DEFAULT_MANIFEST = 'processed_excel_files.txt'
MASTER_SUMMARY = 'master_acquisition_summary.xlsx'
DEFAULT_CONFIG = Path(__file__).resolve().parent / 'pocket_csv_to_excel_gui.json'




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


class ConverterGUI(TkinterDnD.Tk if DND_AVAILABLE else tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('PocketSDR CSV to Excel')
        self.geometry('1050x900')
        self.minsize(800, 660)
        self.paths = []
        self.batch_root = tk.StringVar(value='')
        self.batch_files = []
        self.batch_checked = set()
        self.batch_scanned_root = None
        self.batch_nodes = {}
        self.batch_folders = {}
        self.batch_count = tk.StringVar(value='No directory scanned')
        self.batch_preview = tk.StringVar(value='Select an input directory, then Scan.')
        self.source_mode = tk.StringVar(value='directory')
        self.run_histories = {}
        self.run_selected = set()
        self.run_nodes = {}
        self.run_summary_text = tk.StringVar(value='No acquisition run history loaded')
        self.comparison_group = tk.StringVar(value='rf_mhz, tx_watermark, tx_power_category')
        self.comparison_metric = tk.StringVar(value='z_score')
        self.comparison_aggregation = tk.StringVar(value='mean')
        self.comparison_filters = tk.StringVar(value='txrx_match_status=matched')
        self.skip_existing = tk.BooleanVar(value=True)
        self._preview_txrx_path = None
        self._preview_txrx_index = None
        self.output = tk.StringVar(value=str(DEFAULT_OUTPUT_DIR))
        self.manifest = tk.StringVar(value=DEFAULT_MANIFEST)
        self.reconciliation = tk.StringVar(value='')
        self.txrx_workbook = tk.StringVar(value='')
        self.status = tk.StringVar(value='Ready')
        self.events = queue.Queue()
        self._build()
        for var in (self.output, self.txrx_workbook):
            var.trace_add('write', lambda *_: self._refresh_batch_checks())
        self._load_default()
        self.after(100, self._poll)

    def _build(self):
        frame = _scrollable_content(self, padding=14)
        self.input_tabs = ttk.Notebook(frame)
        self.input_tabs.pack(fill='both', expand=True, pady=(0, 10))
        selected_tab = ttk.Frame(self.input_tabs, padding=4)
        batch_tab = ttk.Frame(self.input_tabs, padding=4)
        self.input_tabs.add(selected_tab, text='Selected CSV Files')
        self.input_tabs.add(batch_tab, text='Recursive Batch')

        files_frame = ttk.Frame(selected_tab)
        files_frame.pack(fill='both', expand=True, pady=(5, 7))
        self.listbox = tk.Listbox(files_frame, selectmode='extended', height=8)
        self.listbox.pack(side='left', fill='both', expand=True)
        scroll = ttk.Scrollbar(files_frame, orient='vertical', command=self.listbox.yview)
        scroll.pack(side='right', fill='y')
        self.listbox.configure(yscrollcommand=scroll.set)
        if DND_AVAILABLE:
            self.listbox.drop_target_register(DND_FILES)
            self.listbox.dnd_bind('<<Drop>>', self._on_drop)
            ttk.Label(selected_tab, text='Drag and drop CSV files onto the list above').pack(anchor='w')
        else:
            ttk.Label(selected_tab, text='For drag and drop: pip install tkinterdnd2').pack(anchor='w')

        file_buttons = ttk.Frame(selected_tab)
        file_buttons.pack(fill='x', pady=(0, 6))
        ttk.Button(file_buttons, text='Add CSV files…', command=self._add).pack(side='left')
        ttk.Button(file_buttons, text='Remove selected', command=self._remove).pack(side='left', padx=6)
        ttk.Button(file_buttons, text='Clear', command=self._clear).pack(side='left')

        root_row = ttk.Frame(batch_tab)
        root_row.pack(fill='x', pady=(2, 5))
        ttk.Label(root_row, text='Input root (.csv recursively)').pack(side='left', padx=(0, 6))
        ttk.Entry(root_row, textvariable=self.batch_root).pack(side='left', fill='x', expand=True)
        ttk.Button(root_row, text='Browse…', command=self._browse_batch_root).pack(side='left', padx=5)
        ttk.Button(root_row, text='Scan / Refresh', command=self._scan_batch).pack(side='left')
        select_row = ttk.Frame(batch_tab)
        select_row.pack(fill='x', pady=(0, 5))
        ttk.Button(select_row, text='Select All', command=lambda: self._select_batch(True)).pack(side='left')
        ttk.Button(select_row, text='Deselect All', command=lambda: self._select_batch(False)).pack(side='left', padx=6)
        ttk.Label(select_row, textvariable=self.batch_count).pack(side='right')
        mode_row = ttk.Frame(batch_tab)
        mode_row.pack(fill='x', pady=(0, 4))
        ttk.Radiobutton(mode_row, text='All discovered CSVs', variable=self.source_mode,
                        value='directory', command=self._update_batch_sources).pack(side='left')
        ttk.Radiobutton(mode_row, text='Selected acquisition runs', variable=self.source_mode,
                        value='runs', command=self._update_batch_sources).pack(side='left', padx=12)
        ttk.Button(mode_row, text='Scan Run History', command=self._scan_runs).pack(side='left')
        ttk.Button(mode_row, text='All Runs', command=lambda: self._select_runs(True)).pack(side='left', padx=4)
        ttk.Button(mode_row, text='No Runs', command=lambda: self._select_runs(False)).pack(side='left')
        ttk.Label(mode_row, textvariable=self.run_summary_text).pack(side='right')
        runs_frame = ttk.Frame(batch_tab)
        runs_frame.pack(fill='x', pady=(0, 4))
        self.run_tree = ttk.Treeview(runs_frame, columns=('use', 'eligible', 'unavailable', 'summary'),
                                     show='tree headings', height=4, selectmode='browse', style='PocketBatch.Treeview')
        self.run_tree.heading('#0', text='Run ID')
        self.run_tree.heading('use', text='Use')
        self.run_tree.heading('eligible', text='Available CSVs')
        self.run_tree.heading('unavailable', text='Unusable jobs')
        self.run_tree.heading('summary', text='batch_summary.csv location')
        self.run_tree.column('#0', width=165)
        self.run_tree.column('use', width=42, anchor='center', stretch=False)
        self.run_tree.column('eligible', width=110, anchor='center', stretch=False)
        self.run_tree.column('unavailable', width=105, anchor='center', stretch=False)
        self.run_tree.column('summary', width=270)
        self.run_tree.pack(side='left', fill='x', expand=True)
        self.run_tree.bind('<Button-1>', self._click_run_tree)
        self.run_tree.bind('<space>', self._space_run_tree)

        # Panes let the user resize the file tree without clipping text.
        panes = ttk.PanedWindow(batch_tab, orient='vertical')
        panes.pack(fill='both', expand=True)
        tree_frame = ttk.Frame(panes)
        preview_frame = ttk.LabelFrame(panes, text='Output preview (TX RF frequency / relative input path)', padding=6)
        panes.add(tree_frame, weight=4)
        panes.add(preview_frame, weight=1)
        style = ttk.Style(self)
        row_height = max(24, tkfont.nametofont('TkDefaultFont').metrics('linespace') + 9)
        style.configure('PocketBatch.Treeview', rowheight=row_height)
        self.batch_tree = ttk.Treeview(tree_frame, columns=('process',),
                                       style='PocketBatch.Treeview', selectmode='browse')
        self.batch_tree.heading('#0', text='Directory / CSV file')
        self.batch_tree.heading('process', text='Process')
        self.batch_tree.column('#0', width=460, minwidth=180)
        self.batch_tree.column('process', width=80, minwidth=70, anchor='center', stretch=False)
        self.batch_tree.pack(side='left', fill='both', expand=True)
        tree_scroll = ttk.Scrollbar(tree_frame, orient='vertical', command=self.batch_tree.yview)
        tree_scroll.pack(side='right', fill='y')
        self.batch_tree.configure(yscrollcommand=tree_scroll.set)
        self.batch_tree.bind('<Button-1>', self._click_batch_tree)
        self.batch_tree.bind('<space>', self._space_batch_tree)
        ttk.Label(preview_frame, textvariable=self.batch_preview,
                  justify='left', wraplength=650).pack(fill='both', expand=True)

        ttk.Label(frame, text='Output directory (recursive: RF frequency / source folders / one XLSX per CSV)').pack(anchor='w')
        output_frame = ttk.Frame(frame)
        output_frame.pack(fill='x', pady=(5, 7))
        ttk.Entry(output_frame, textvariable=self.output).pack(side='left', fill='x', expand=True)
        ttk.Button(output_frame, text='Browse…', command=self._browse_output).pack(side='left', padx=(8, 0))

        ttk.Label(frame, text='Processed-workbooks list (.txt; relative to output directory)').pack(anchor='w')
        ttk.Entry(frame, textvariable=self.manifest).pack(fill='x', pady=(5, 8))

        ttk.Label(frame, text='TX/RX log reconciliation workbook (.xlsx, optional; primary TX source)').pack(anchor='w')
        txrx_frame = ttk.Frame(frame)
        txrx_frame.pack(fill='x', pady=(5, 9))
        ttk.Entry(txrx_frame, textvariable=self.txrx_workbook).pack(side='left', fill='x', expand=True)
        ttk.Button(txrx_frame, text='Browse…', command=self._browse_txrx).pack(side='left', padx=(8, 0))

        ttk.Label(frame, text='Filename correction remarks (.txt, optional)').pack(anchor='w')
        recon_frame = ttk.Frame(frame)
        recon_frame.pack(fill='x', pady=(5, 14))
        ttk.Entry(recon_frame, textvariable=self.reconciliation).pack(side='left', fill='x', expand=True)
        ttk.Button(recon_frame, text='Browse…', command=self._browse_reconciliation).pack(side='left', padx=(8, 0))

        comparison_frame = ttk.LabelFrame(frame, text='Custom comparison in master Excel (recursive batch)', padding=6)
        comparison_frame.pack(fill='x', pady=(3, 5))
        group_row = ttk.Frame(comparison_frame)
        group_row.pack(fill='x', pady=2)
        ttk.Label(group_row, text='Group by').pack(side='left')
        ttk.Entry(group_row, textvariable=self.comparison_group).pack(side='left', fill='x', expand=True, padx=5)
        metric_row = ttk.Frame(comparison_frame)
        metric_row.pack(fill='x', pady=2)
        ttk.Label(metric_row, text='Metric').pack(side='left')
        ttk.Combobox(metric_row, textvariable=self.comparison_metric, values=COMPARISON_METRICS,
                     state='readonly', width=19).pack(side='left', padx=5)
        ttk.Label(metric_row, text='Aggregate').pack(side='left', padx=(10, 0))
        ttk.Combobox(metric_row, textvariable=self.comparison_aggregation,
                     values=COMPARISON_AGGREGATIONS, state='readonly', width=12).pack(side='left', padx=5)
        ttk.Checkbutton(metric_row, text='Reuse valid existing XLSX', variable=self.skip_existing).pack(side='right')
        filter_row = ttk.Frame(comparison_frame)
        filter_row.pack(fill='x', pady=2)
        ttk.Label(filter_row, text='Filters').pack(side='left')
        ttk.Entry(filter_row, textvariable=self.comparison_filters).pack(side='left', fill='x', expand=True, padx=5)
        ttk.Label(comparison_frame, text='Keys: ' + ', '.join(COMPARISON_DIMENSIONS),
                  foreground='gray', wraplength=780).pack(anchor='w')
        ttk.Label(comparison_frame, text='Example filter: rf_mhz=1592.42; tx_watermark=wm|nowm; code_type=KASAMI',
                  foreground='gray').pack(anchor='w')

        controls = ttk.Frame(frame)
        controls.pack(fill='x')
        self.convert_button = ttk.Button(controls, text='Generate Excel charts', command=self._convert)
        self.convert_button.pack(side='left')
        self.progress = ttk.Progressbar(controls, mode='determinate', length=130)
        self.progress.pack(side='left', padx=12)
        ttk.Label(controls, textvariable=self.status).pack(side='right')

        presets = ttk.Frame(frame)
        presets.pack(fill='x', pady=(8, 0))
        ttk.Button(presets, text='Save As...', command=self._save_as).pack(side='left')
        ttk.Button(presets, text='Save as Default', command=self._save_default).pack(side='left', padx=6)
        ttk.Button(presets, text='Load...', command=self._load_preset).pack(side='left')

        ttk.Label(frame, text='Log').pack(anchor='w', pady=(10, 4))
        self.log = tk.Text(frame, height=6, state='disabled', wrap='word')
        self.log.pack(fill='both', expand=True)

    def _scan_runs(self, selected=None):
        try:
            self.run_histories, warnings = scan_run_histories(self.batch_root.get().strip())
        except ValueError as exc:
            messagebox.showerror('Run history', str(exc))
            return
        self.run_selected = set(self.run_histories) if selected is None else set(selected) & set(self.run_histories)
        self.run_nodes.clear()
        self.run_tree.delete(*self.run_tree.get_children())
        for key, run in sorted(self.run_histories.items(), key=lambda item: item[1]['latest'], reverse=True):
            item = self.run_tree.insert('', 'end', text=run['id'], values=(
                '[x]' if key in self.run_selected else '[ ]', len(run['outputs']),
                run['failed'] + run['missing'], str(run['summary'])))
            self.run_nodes[item] = key
        self.run_summary_text.set(f'{len(self.run_histories)} runs found')
        for warning in warnings[:8]:
            self._append_log('History warning: ' + warning)
        if self.source_mode.get() == 'runs':
            self._update_batch_sources()

    def _click_run_tree(self, event):
        if self.run_tree.identify_region(event.x, event.y) == 'cell' and self.run_tree.identify_column(event.x) == '#1':
            item = self.run_tree.identify_row(event.y)
            self._toggle_run(item)

    def _space_run_tree(self, _event):
        self._toggle_run(self.run_tree.focus())

    def _select_runs(self, selected):
        self.run_selected = set(self.run_histories) if selected else set()
        for item, key in self.run_nodes.items():
            self.run_tree.set(item, 'use', '[x]' if key in self.run_selected else '[ ]')
        if self.source_mode.get() == 'runs':
            self._update_batch_sources()

    def _toggle_run(self, item):
        key = self.run_nodes.get(item)
        if key is None:
            return
        if key in self.run_selected:
            self.run_selected.remove(key)
        else:
            self.run_selected.add(key)
        self.run_tree.set(item, 'use', '[x]' if key in self.run_selected else '[ ]')
        if self.source_mode.get() == 'runs':
            self._update_batch_sources()

    def _update_batch_sources(self):
        if not self.batch_root.get().strip() or not Path(self.batch_root.get()).is_dir():
            return
        if self.source_mode.get() == 'runs':
            sources = set(files_for_runs(self.run_histories, self.run_selected))
        else:
            try:
                sources = set(discover_csv_files(self.batch_root.get()))
            except ValueError:
                return
        self._show_batch_files(sorted(sources))

    def _show_batch_files(self, sources, selected=None):
        """Show a selected subset of files in the existing recursive tree."""
        previous, prior = set(self.batch_checked), set(self.batch_files)
        root = Path(self.batch_root.get()).expanduser().resolve()
        if self.batch_scanned_root != root:
            previous.clear()
            prior.clear()
        self.batch_scanned_root = root
        self.batch_files = list(sources)
        self.batch_checked = (set(sources) & set(selected) if selected is not None else
                              (previous & set(sources)) | (set(sources) - prior))
        self.batch_tree.delete(*self.batch_tree.get_children())
        self.batch_nodes.clear()
        self.batch_folders.clear()
        parent = self.batch_tree.insert('', 'end', text=str(root), open=True)
        self.batch_folders[parent] = root
        folder_ids = {root: parent}
        for source in sources:
            folder = root
            for part in source.relative_to(root).parts[:-1]:
                child = folder / part
                if child not in folder_ids:
                    folder_ids[child] = self.batch_tree.insert(folder_ids[folder], 'end', text=part, open=False)
                    self.batch_folders[folder_ids[child]] = child
                folder = child
            item = self.batch_tree.insert(folder_ids[folder], 'end', text=source.name)
            self.batch_nodes[item] = source
        self._refresh_batch_checks()

    def _browse_batch_root(self):
        directory = filedialog.askdirectory(title='Select acquisition CSV root directory',
                    initialdir=self.batch_root.get() if Path(self.batch_root.get()).is_dir() else str(Path.home()))
        if directory:
            self.batch_root.set(directory)
            self._scan_batch()

    def _scan_batch(self, selected=None):
        try:
            files = discover_csv_files(self.batch_root.get().strip())
        except ValueError as exc:
            messagebox.showerror('Invalid input directory', str(exc))
            return
        self._scan_runs()
        if self.source_mode.get() == 'runs':
            sources = sorted(files_for_runs(self.run_histories, self.run_selected))
        else:
            sources = files
        self._show_batch_files(sources, selected=selected)

    def _refresh_batch_checks(self):
        for item, path in self.batch_nodes.items():
            self.batch_tree.set(item, 'process', '[x]' if path in self.batch_checked else '[ ]')
        for item, folder in self.batch_folders.items():
            contents = [p in self.batch_checked for p in self.batch_files
                        if p == folder or folder in p.parents]
            check = '[x]' if contents and all(contents) else '[-]' if any(contents) else '[ ]'
            self.batch_tree.set(item, 'process', check)
        count = len(self.batch_checked)
        self.batch_count.set(f'{count} selected / {len(self.batch_files)} found')
        if count:
            first = sorted(self.batch_checked, key=str)[0]
            root = Path(self.batch_root.get()).expanduser().resolve()
            try:
                workbook_path = self.txrx_workbook.get().strip()
                if workbook_path != self._preview_txrx_path:
                    self._preview_txrx_index = read_txrx_workbook(workbook_path) if workbook_path else None
                    self._preview_txrx_path = workbook_path
                rf_dir = rf_output_folder(first, self._preview_txrx_index)
            except (ValueError, OSError) as exc:
                self.batch_preview.set(f'RF lookup unavailable: {exc}')
                return
            target = (Path(self.output.get()).expanduser() / rf_dir /
                      first.relative_to(root).with_suffix('.xlsx'))
            self.batch_preview.set(f'First selected: {first.relative_to(root)}\nExcel output: {target}\n'
                                   f'{count} workbook(s) planned; RF_UNKNOWN means no confirmed TX RF match.')
        else:
            self.batch_preview.set('No CSV files selected. Scan a directory or select files in the tree.')

    def _toggle_batch_item(self, item):
        if item in self.batch_nodes:
            paths = [self.batch_nodes[item]]
        elif item in self.batch_folders:
            folder = self.batch_folders[item]
            paths = [p for p in self.batch_files if p == folder or folder in p.parents]
        else:
            return
        enable = any(p not in self.batch_checked for p in paths)
        if enable:
            self.batch_checked.update(paths)
        else:
            self.batch_checked.difference_update(paths)
        self._refresh_batch_checks()

    def _click_batch_tree(self, event):
        if self.batch_tree.identify_region(event.x, event.y) == 'cell' and self.batch_tree.identify_column(event.x) == '#1':
            item = self.batch_tree.identify_row(event.y)
            if item:
                self._toggle_batch_item(item)
                return 'break'

    def _space_batch_tree(self, _event):
        item = self.batch_tree.focus()
        if item:
            self._toggle_batch_item(item)
        return 'break'

    def _select_batch(self, value):
        self.batch_checked = set(self.batch_files) if value else set()
        self._refresh_batch_checks()

    def _configuration(self):
        return {'inputs': [str(path) for path in self.paths],
                'batch_root': self.batch_root.get(),
                'batch_selected': [str(p) for p in sorted(self.batch_checked)],
                'source_mode': self.source_mode.get(),
                'selected_runs': sorted(self.run_selected),
                'comparison_group': self.comparison_group.get(),
                'comparison_metric': self.comparison_metric.get(),
                'comparison_aggregation': self.comparison_aggregation.get(),
                'comparison_filters': self.comparison_filters.get(),
                'skip_existing': self.skip_existing.get(),
                'input_tab': self.input_tabs.index(self.input_tabs.select()),
                'output': self.output.get(), 'manifest': self.manifest.get(),
                'txrx_workbook': self.txrx_workbook.get(),
                'reconciliation': self.reconciliation.get()}

    def _apply_configuration(self, config):
        if not isinstance(config, dict):
            raise ValueError('Configuration must be a JSON object')
        paths = config.get('inputs', [])
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise ValueError('inputs must be a list of filenames')
        for name in ('output', 'manifest', 'txrx_workbook', 'reconciliation'):
            if name in config and not isinstance(config[name], str):
                raise ValueError(f'{name} must be a string')
        self.paths.clear()
        self.listbox.delete(0, 'end')
        # Retain missing paths for review instead of silently dropping saved inputs.
        for name in dict.fromkeys(paths):
            path = Path(name).expanduser().resolve()
            self.paths.append(path)
            self.listbox.insert('end', str(path))
        for name in ('output', 'manifest', 'txrx_workbook', 'reconciliation'):
            if name in config:
                getattr(self, name).set(config[name])
        for key, variable in (('comparison_group', self.comparison_group),
                              ('comparison_metric', self.comparison_metric),
                              ('comparison_aggregation', self.comparison_aggregation),
                              ('comparison_filters', self.comparison_filters)):
            if key in config:
                variable.set(str(config[key]))
        if 'skip_existing' in config:
            self.skip_existing.set(bool(config['skip_existing']))
        self.source_mode.set(config.get('source_mode', 'directory'))
        if 'batch_root' in config:
            self.batch_root.set(str(config['batch_root']))
            if self.batch_root.get().strip() and Path(self.batch_root.get()).is_dir():
                selected = ([Path(p).expanduser().resolve() for p in config['batch_selected']]
                            if 'batch_selected' in config else None)
                self._scan_batch(selected=selected)
                if 'selected_runs' in config:
                    self.run_selected = set(config['selected_runs']) & set(self.run_histories)
                    for item, key in self.run_nodes.items():
                        self.run_tree.set(item, 'use', '[x]' if key in self.run_selected else '[ ]')
                    if self.source_mode.get() == 'runs':
                        self._show_batch_files(sorted(files_for_runs(self.run_histories, self.run_selected)), selected)
        if config.get('input_tab') in (0, 1):
            self.input_tabs.select(config['input_tab'])
        self.status.set(f'Loaded preset ({len(self.paths)} manual file(s), '
                        f'{len(self.batch_checked)} recursive file(s))')

    def _write_config(self, path):
        path = Path(path)
        if path.exists() and not messagebox.askyesno('Overwrite configuration?',
                f'Overwrite existing configuration?\n{path}'):
            return
        try:
            path.write_text(json.dumps(self._configuration(), indent=2) + '\n', encoding='utf-8')
            self.status.set(f'Saved configuration: {path.name}')
        except OSError as exc:
            messagebox.showerror('Save failed', str(exc))

    def _save_as(self):
        path = filedialog.asksaveasfilename(title='Save configuration as',
                  defaultextension='.json', initialfile='pocket_excel_params.json',
                  filetypes=[('JSON files', '*.json'), ('All files', '*.*')])
        if path:
            self._write_config(path)

    def _save_default(self):
        self._write_config(DEFAULT_CONFIG)

    def _load_config(self, path):
        self._apply_configuration(json.loads(Path(path).read_text(encoding='utf-8')))

    def _load_default(self):
        if DEFAULT_CONFIG.is_file():
            try:
                self._load_config(DEFAULT_CONFIG)
            except (OSError, ValueError, TypeError) as exc:
                messagebox.showwarning('Default configuration',
                                       f'Could not load {DEFAULT_CONFIG}:\n{exc}')

    def _load_preset(self):
        path = filedialog.askopenfilename(title='Load configuration',
                       filetypes=[('JSON files', '*.json'), ('All files', '*.*')])
        if path:
            try:
                self._load_config(path)
            except (OSError, ValueError, TypeError) as exc:
                messagebox.showerror('Load failed', str(exc))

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
        name = filedialog.askdirectory(title='Select output directory',
                                       initialdir=self.output.get() if Path(self.output.get()).is_dir() else str(Path.cwd()))
        if name:
            self.output.set(name)

    def _browse_txrx(self):
        name = filedialog.askopenfilename(title='Select complete TX/RX reconciliation workbook',
                                          filetypes=[('Excel workbooks', '*.xlsx'), ('All files', '*.*')])
        if name:
            self.txrx_workbook.set(name)

    def _browse_reconciliation(self):
        name = filedialog.askopenfilename(title='Select TX/RX filename reconciliation checklist',
                                         filetypes=[('Text files', '*.txt'), ('All files', '*.*')])
        if name:
            self.reconciliation.set(name)

    def _append_log(self, text):
        self.log.configure(state='normal')
        self.log.insert('end', text + '\n')
        self.log.see('end')
        self.log.configure(state='disabled')

    def _convert(self):
        try:
            if not self.output.get().strip():
                raise ValueError('Select an output directory')
            recursive = self.input_tabs.index(self.input_tabs.select()) == 1
            if recursive:
                # Rescan if the directory text changed since the last discovery.
                root = Path(self.batch_root.get()).expanduser().resolve()
                if not root.is_dir():
                    raise ValueError(f'Input root is not a directory: {root}')
                if self.batch_scanned_root != root or any(root not in p.parents for p in self.batch_files):
                    raise ValueError('Input directory changed; click Scan / Refresh before converting')
                inputs = sorted(self.batch_checked)
            else:
                inputs = self.paths
                root = None
            reconciliation = (read_reconciliation(self.reconciliation.get().strip())
                              if self.reconciliation.get().strip() else None)
            txrx = (read_txrx_workbook(self.txrx_workbook.get().strip())
                    if self.txrx_workbook.get().strip() else None)
            plan, manifest = prepare_batch(inputs, self.output.get().strip(),
                                          self.manifest.get().strip(), input_root=root, txrx=txrx)
            comparison = parse_comparison_spec(self.comparison_group.get(),
                     self.comparison_metric.get(), self.comparison_aggregation.get(),
                     self.comparison_filters.get()) if recursive else None
            source_runs = (files_for_runs(self.run_histories, self.run_selected)
                           if recursive and self.source_mode.get() == 'runs' else {})
        except (ValueError, OSError) as exc:
            messagebox.showerror('Invalid batch', str(exc))
            return
        master = Path(self.output.get()).expanduser().resolve() / MASTER_SUMMARY if recursive else None
        existing = existing_outputs(plan if not (recursive and self.skip_existing.get()) else [], manifest, master)
        if existing and not messagebox.askyesno('Overwrite existing outputs?',
                f'{len(existing)} existing output file(s) would be replaced.\n\n'
                + '\n'.join(str(p) for p in existing[:8])
                + ('\n...' if len(existing) > 8 else '') + '\n\nProceed?'):
            return
        self.convert_button.configure(state='disabled')
        self.progress.configure(maximum=len(plan), value=0)
        self.status.set('Converting…')
        self._append_log(f'Converting {len(plan)} CSV file(s) to {Path(self.output.get()).resolve()}')
        threading.Thread(target=self._worker, args=(plan, manifest, reconciliation, txrx,
                         master, source_runs, comparison, self.skip_existing.get() and recursive), daemon=True).start()

    def _worker(self, plan, manifest, reconciliation, txrx, master, source_runs, comparison, skip_existing):
        def report(index, total, source, target, sheets, error):
            self.events.put(('progress', index, total, source, target, sheets, str(error) if error else None))
        try:
            successes, failures = convert_batch(plan, manifest, progress=report,
                                                reconciliation=reconciliation, txrx=txrx,
                                                master_summary=master, source_runs=source_runs,
                                                comparison=comparison, skip_existing=skip_existing)
            self.events.put(('done', manifest, len(successes), failures, master))
        except Exception as exc:
            self.events.put(('error', str(exc)))

    def _poll(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == 'progress':
                    _, index, total, source, target, sheets, error = event
                    self.progress.configure(value=index)
                    self.status.set(f'{index}/{total} processed')
                    if error:
                        self._append_log(f'FAILED: {source}: {error}')
                    else:
                        self._append_log(f'Created {target} ({sheets} signal chart sheets)')
                    continue
                self.convert_button.configure(state='normal')
                if event[0] == 'done':
                    _, manifest, count, failures, master = event
                    self.status.set(f'Completed: {count} succeeded, {len(failures)} failed')
                    self._append_log(f'Workbook list: {manifest}')
                    if master is not None and count:
                        self._append_log(f'Master summary: {master}')
                    messagebox.showinfo('Batch completed',
                        f'{count} workbook(s) created; {len(failures)} failed.\n\nManifest: {manifest}')
                else:
                    self.status.set('Failed')
                    self._append_log('ERROR: ' + event[1])
                    messagebox.showerror('Conversion failed', event[1])
        except queue.Empty:
            pass
        self.after(100, self._poll)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Convert each PocketSDR acquisition CSV into its own Excel chart workbook. '
                    'Use -gui for the drag-and-drop interface.')
    parser.add_argument('csv', nargs='*', type=Path, help='Input acquisition CSV file(s)')
    parser.add_argument('--input-root', type=Path,
                        help='Recursively discover CSVs; output grouped by matched TX RF frequency and source path')
    parser.add_argument('--run-history-root', type=Path,
                        help='Find all batch_summary.csv histories recursively under this directory')
    parser.add_argument('--run-id', action='append', default=[],
                        help='Choose acquisition run IDs from --run-history-root (repeatable); default all runs')
    parser.add_argument('--group-by', default=None,
                        help='Comma-separated grouping fields for master Custom Comparison sheet')
    parser.add_argument('--metric', choices=COMPARISON_METRICS, default=None)
    parser.add_argument('--aggregate', choices=COMPARISON_AGGREGATIONS, default=None)
    parser.add_argument('--filters', default=None,
                        help='Comparison filters as field=value1|value2;field=value')
    parser.add_argument('--skip-existing', action='store_true', help='Reuse valid existing detailed XLSX files')
    parser.add_argument('-o', '--output', type=Path, default=None,
                        help='Output directory (default: ./excel_charts)')
    parser.add_argument('--manifest', default=None,
                        help='List of successful XLSX paths (default: processed_excel_files.txt in output directory)')
    parser.add_argument('--reconciliation', type=Path, help='Filename correction/review remarks .txt (A-D format)')
    parser.add_argument('--txrx-workbook', type=Path,
                        help='Complete TX/RX reconciliation .xlsx (TX RX Matches sheet; primary TX source)')
    parser.add_argument('-gui', '--gui', action='store_true', help='Launch graphical interface')
    parser.add_argument('-y', '--overwrite', action='store_true',
                        help='Allow replacing existing XLSX and manifest files (CLI mode)')
    args = parser.parse_args(argv)
    if sum(bool(x) for x in (args.input_root, args.run_history_root, args.csv)) > 1:
        parser.error('Use only one of positional CSV files, --input-root, or --run-history-root')
    if args.run_id and not args.run_history_root:
        parser.error('--run-id requires --run-history-root')

    if args.gui:
        app = ConverterGUI()
        if args.csv:
            app._clear()
            app._add_paths(args.csv)
        if args.input_root is not None or args.run_history_root is not None:
            app.batch_root.set(str(args.run_history_root or args.input_root))
            app.source_mode.set('runs' if args.run_history_root else 'directory')
            app._scan_batch()
            if args.run_id and args.run_history_root:
                app.run_selected = {k for k,v in app.run_histories.items() if v['id'] in args.run_id}
                app._update_batch_sources()
            app.input_tabs.select(1)
        if args.group_by is not None:
            app.comparison_group.set(args.group_by)
        if args.metric is not None:
            app.comparison_metric.set(args.metric)
        if args.aggregate is not None:
            app.comparison_aggregation.set(args.aggregate)
        if args.filters is not None:
            app.comparison_filters.set(args.filters)
        if args.skip_existing:
            app.skip_existing.set(True)
        if args.output is not None:
            app.output.set(str(args.output))
        if args.manifest is not None:
            app.manifest.set(args.manifest)
        if args.reconciliation:
            app.reconciliation.set(str(args.reconciliation))
        if args.txrx_workbook:
            app.txrx_workbook.set(str(args.txrx_workbook))
        app.mainloop()
        return 0

    try:
        root = args.run_history_root or args.input_root
        source_runs = {}
        if args.run_history_root:
            histories, warnings = scan_run_histories(root)
            if warnings:
                for item in warnings:
                    print('WARNING: ' + item, file=sys.stderr)
            if args.run_id and not set(args.run_id) <= {v['id'] for v in histories.values()}:
                raise ValueError('Some --run-id values were not found in acquisition histories')
            selected = {key for key, value in histories.items() if not args.run_id or value['id'] in args.run_id}
            source_runs = files_for_runs(histories, selected)
            inputs = sorted(source_runs)
        else:
            inputs = discover_csv_files(args.input_root) if args.input_root is not None else args.csv
        reconciliation = read_reconciliation(args.reconciliation) if args.reconciliation else None
        txrx = read_txrx_workbook(args.txrx_workbook) if args.txrx_workbook else None
        plan, manifest = prepare_batch(inputs, args.output or DEFAULT_OUTPUT_DIR,
                                       args.manifest or DEFAULT_MANIFEST,
                                       input_root=root, txrx=txrx)
        master = Path(args.output or DEFAULT_OUTPUT_DIR).expanduser().resolve() / MASTER_SUMMARY if root else None
        comparison = parse_comparison_spec(
            args.group_by or 'rf_mhz,tx_watermark,tx_power_category',
            args.metric or 'z_score', args.aggregate or 'mean',
            args.filters if args.filters is not None else 'txrx_match_status=matched') if root else None
        existing = existing_outputs(plan, manifest, master) if not args.skip_existing else []
        if existing and not args.overwrite:
            parser.error(f'Output already exists: {existing[0]} (use -y to overwrite)')
        def show_progress(index, total, source, target, sheets, error):
            if error:
                print(f'[{index}/{total}] FAILED {source}: {error}', file=sys.stderr)
            else:
                print(f'[{index}/{total}] {source} -> {target} ({sheets} charts sheets)')
        successes, failures = convert_batch(plan, manifest, progress=show_progress,
                                           reconciliation=reconciliation, txrx=txrx,
                                           master_summary=master, comparison=comparison,
                                           source_runs=source_runs, skip_existing=args.skip_existing)
    except (ValueError, OSError) as exc:
        parser.exit(1, f'Conversion failed: {exc}\n')
    print(f'Processed {len(plan)} CSV(s): {len(successes)} succeeded, {len(failures)} failed.')
    print(f'Workbook list: {manifest}')
    if master is not None and successes:
        print(f'Master acquisition summary: {master}')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
