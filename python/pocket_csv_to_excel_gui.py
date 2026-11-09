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

from openpyxl import Workbook, load_workbook
from openpyxl.chart import LineChart, Reference
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter
import os
import queue
import sys
import tempfile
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


def prepare_batch(inputs, output_dir, manifest_name='processed_excel_files.txt'):
    """Validate filenames and return (input, output) pairs and manifest path."""
    output_dir = Path(output_dir).expanduser().resolve()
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
        target = output_dir / (source.stem + '.xlsx')
        if target.name.casefold() in output_names:
            raise ValueError(f'Input filenames would produce the same Excel filename: {target.name}')
        output_names.add(target.name.casefold())
        plan.append((source, target))
    if not plan:
        raise ValueError('Select at least one input CSV file')
    if manifest in (target for _, target in plan):
        raise ValueError('Manifest path conflicts with an Excel output file')
    return plan, manifest


def existing_outputs(plan, manifest):
    return [p for p in [*(target for _, target in plan), manifest] if p.exists()]


def convert_batch(plan, manifest, progress=None, reconciliation=None, txrx=None):
    """Convert independently; write a newline-separated list of successful XLSX paths."""
    successes = []
    failures = []
    for index, (source, target) in enumerate(plan, start=1):
        temp = None
        try:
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
    return successes, failures



DEFAULT_OUTPUT_DIR = Path.cwd() / 'excel_charts'
DEFAULT_MANIFEST = 'processed_excel_files.txt'
DEFAULT_CONFIG = Path(__file__).resolve().parent / 'pocket_csv_to_excel_gui.json'




class ConverterGUI(TkinterDnD.Tk if DND_AVAILABLE else tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('PocketSDR CSV to Excel')
        self.geometry('820x685')
        self.minsize(620, 400)
        self.paths = []
        self.output = tk.StringVar(value=str(DEFAULT_OUTPUT_DIR))
        self.manifest = tk.StringVar(value=DEFAULT_MANIFEST)
        self.reconciliation = tk.StringVar(value='')
        self.txrx_workbook = tk.StringVar(value='')
        self.status = tk.StringVar(value='Ready')
        self.events = queue.Queue()
        self._build()
        self._load_default()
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

        ttk.Label(frame, text='Output directory (one XLSX per CSV)').pack(anchor='w')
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

    def _configuration(self):
        return {'inputs': [str(path) for path in self.paths],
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
        self.status.set(f'Loaded preset ({len(self.paths)} file(s))')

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
            plan, manifest = prepare_batch(self.paths, self.output.get().strip(), self.manifest.get().strip())
            reconciliation = (read_reconciliation(self.reconciliation.get().strip())
                              if self.reconciliation.get().strip() else None)
            txrx = (read_txrx_workbook(self.txrx_workbook.get().strip())
                    if self.txrx_workbook.get().strip() else None)
        except (ValueError, OSError) as exc:
            messagebox.showerror('Invalid batch', str(exc))
            return
        existing = existing_outputs(plan, manifest)
        if existing and not messagebox.askyesno('Overwrite existing outputs?',
                f'{len(existing)} existing output file(s) would be replaced.\n\n'
                + '\n'.join(str(p) for p in existing[:8])
                + ('\n...' if len(existing) > 8 else '') + '\n\nProceed?'):
            return
        self.convert_button.configure(state='disabled')
        self.progress.configure(maximum=len(plan), value=0)
        self.status.set('Converting…')
        self._append_log(f'Converting {len(plan)} CSV file(s) to {Path(self.output.get()).resolve()}')
        threading.Thread(target=self._worker, args=(plan, manifest, reconciliation, txrx), daemon=True).start()

    def _worker(self, plan, manifest, reconciliation, txrx):
        def report(index, total, source, target, sheets, error):
            self.events.put(('progress', index, total, source, target, sheets, str(error) if error else None))
        try:
            successes, failures = convert_batch(plan, manifest, progress=report,
                                                reconciliation=reconciliation, txrx=txrx)
            self.events.put(('done', manifest, len(successes), failures))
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
                    _, manifest, count, failures = event
                    self.status.set(f'Completed: {count} succeeded, {len(failures)} failed')
                    self._append_log(f'Workbook list: {manifest}')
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

    if args.gui:
        app = ConverterGUI()
        if args.csv:
            app._clear()
            app._add_paths(args.csv)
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
        plan, manifest = prepare_batch(args.csv, args.output or DEFAULT_OUTPUT_DIR, args.manifest or DEFAULT_MANIFEST)
        reconciliation = read_reconciliation(args.reconciliation) if args.reconciliation else None
        txrx = read_txrx_workbook(args.txrx_workbook) if args.txrx_workbook else None
        existing = existing_outputs(plan, manifest)
        if existing and not args.overwrite:
            parser.error(f'Output already exists: {existing[0]} (use -y to overwrite)')
        def show_progress(index, total, source, target, sheets, error):
            if error:
                print(f'[{index}/{total}] FAILED {source}: {error}', file=sys.stderr)
            else:
                print(f'[{index}/{total}] {source} -> {target} ({sheets} charts sheets)')
        successes, failures = convert_batch(plan, manifest, progress=show_progress,
                                           reconciliation=reconciliation, txrx=txrx)
    except (ValueError, OSError) as exc:
        parser.exit(1, f'Conversion failed: {exc}\n')
    print(f'Processed {len(plan)} CSV(s): {len(successes)} succeeded, {len(failures)} failed.')
    print(f'Workbook list: {manifest}')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
