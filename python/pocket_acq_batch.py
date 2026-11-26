"""Headless, sequential recursive acquisition runner for run_pocket_acq_gui.py.

Uses the existing acquisition CLI; does not modify signal processing.
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path


@dataclass(frozen=True)
class BatchJob:
    source: Path
    target: Path
    tint: str
    toff: str


SUMMARY_FIELDS = ('run_id', 'job', 'source', 'output', 'tint_ms', 'toff_ms',
                  'status', 'started', 'ended', 'duration_s', 'exit_code',
                  'command', 'remark')
REQUIRED_SECTIONS = {'SUMMARY', 'CODE_OFFSET_CORRELATIONS', 'DOPPLER_CORRELATIONS'}


def _number(value, positive=False):
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError(f'Invalid millisecond value: {value!r}') from exc
    if not number.is_finite() or number < 0 or (positive and number == 0):
        raise ValueError(f'Invalid millisecond value: {value!r}')
    return '0' if number == 0 else format(number.normalize(), 'f')


def selected_pairs(batch):
    tints = [_number(x, positive=True) for x in batch.get('tints', [])]
    toffs = [_number(x) for x in batch.get('toffs', [])]
    if not tints or not toffs or len(set(tints)) != len(tints) or len(set(toffs)) != len(toffs):
        raise ValueError('Tint and Toff axes must be nonempty, with unique numeric values.')
    mask = batch.get('selected', [])
    if len(mask) != len(tints) or any(not isinstance(row, list) or len(row) != len(toffs) for row in mask):
        raise ValueError('Selected-cell matrix dimensions do not match Tint and Toff axes.')
    if any(not isinstance(value, bool) for row in mask for value in row):
        raise ValueError('Selected-cell matrix must contain true/false values.')
    pairs = [(tint, toff) for i, tint in enumerate(tints)
             for j, toff in enumerate(toffs) if mask[i][j]]
    if not pairs:
        raise ValueError('Select at least one Tint / Toff combination.')
    return pairs


def parse_extensions(text):
    """Normalize comma/space-separated extensions, e.g. '.c64, *.bin'."""
    if not isinstance(text, str):
        raise ValueError('File extensions must be a string, e.g. .c64, .bin')
    parts = re.split(r'[,;\s]+', text.strip())
    extensions = []
    for part in parts:
        if not part:
            continue
        if part.startswith('*.'):
            part = part[1:]
        if not part.startswith('.'):
            part = '.' + part
        if not re.fullmatch(r'\.[A-Za-z0-9][A-Za-z0-9_+-]*', part):
            raise ValueError(f'Invalid file extension: {part!r}')
        if part.lower() not in extensions:
            extensions.append(part.lower())
    if not extensions:
        raise ValueError('Enter at least one file extension, e.g. .c64')
    return tuple(extensions)


def discover_recordings(root, extensions='.c64'):
    """List matching files recursively, rejecting symlinks outside the input root."""
    root = Path(root).resolve()
    allowed = set(parse_extensions(extensions))
    sources = sorted((p for p in root.rglob('*') if p.is_file() and p.suffix.lower() in allowed),
                     key=lambda p: str(p.relative_to(root)))
    return [p for p in sources if p.resolve().is_relative_to(root)]


def prepare_batch(config):
    if not isinstance(config, dict) or not isinstance(config.get('batch'), dict):
        raise ValueError('JSON must contain a batch configuration.')
    batch = config['batch']
    root = Path(str(batch.get('input_root', ''))).expanduser()
    output_root = Path(str(batch.get('output_root', ''))).expanduser()
    if not str(batch.get('input_root', '')).strip() or not root.is_dir():
        raise ValueError(f'Input root directory does not exist: {root}')
    if not str(batch.get('output_root', '')).strip():
        raise ValueError('Specify the batch output root directory.')
    root, output_root = root.resolve(), output_root.resolve()
    if output_root == root:
        raise ValueError('Input and output root directories must be different.')
    if output_root.exists() and not output_root.is_dir():
        raise ValueError(f'Output root is not a directory: {output_root}')
    pairs = selected_pairs(batch)
    extensions = batch.get('extensions', '.c64')
    sources = discover_recordings(root, extensions)
    if not sources:
        raise ValueError(f'No files matching {extensions!r} found recursively under {root}')
    selected_files = batch.get('selected_files')
    if selected_files is not None:
        if not isinstance(selected_files, list) or any(not isinstance(x, str) for x in selected_files):
            raise ValueError('selected_files must be an array of relative input paths.')
        available = {p.relative_to(root).as_posix() for p in sources}
        unknown = set(selected_files) - available
        if unknown:
            raise ValueError('Selected input file(s) are missing: ' + ', '.join(sorted(unknown)[:5]))
        sources = [p for p in sources if p.relative_to(root).as_posix() in selected_files]
        if not sources:
            raise ValueError('No input files selected. Check at least one recording.')
    jobs = []
    for source in sources:                         # Recording-first execution order
        rel_parent = source.relative_to(root).parent
        for tint, toff in pairs:
            target = output_root / rel_parent / f'tint={tint}' / f'toff={toff}' / (source.stem + '.csv')
            jobs.append(BatchJob(source, target, tint, toff))
    if len({job.target for job in jobs}) != len(jobs):
        raise ValueError('Two jobs map to the same CSV output path.')
    return root, output_root, sources, pairs, jobs


def _requested_prns(text):
    result = []
    for part in str(text).split(','):
        part = part.strip()
        match = re.fullmatch(r'(-?\d+)-(-?\d+)', part)
        if match:
            start, end = map(int, match.groups())
            result.extend(range(start, end + 1) if start <= end else range(start, end - 1, -1))
        else:
            result.append(int(part))
    return result


def validate_csv(path, tint, toff, recording=None, values=None, enabled=None):
    """Check CSV structure and acquisition window before reusing an existing file."""
    sections = set()
    counts = {name: 0 for name in REQUIRED_SECTIONS}
    section = None
    header = None
    summary_ok = True
    found_prns = set()
    found_kasami = set()
    sample_ok = True
    if_ok = True
    expected_fs = float(values['-f']) * 1e6 if values and enabled.get('-f', False) else 16.368e6
    expected_fi = float(values['-fi']) * 1e6 if values and enabled.get('-fi', False) else 0
    try:
        with Path(path).open('r', encoding='utf-8-sig', newline='') as handle:
            for line in handle:
                if line.startswith('#'):
                    key, sep, val = line[1:].strip().partition(':')
                    if sep and key == 'sampling_hz':
                        sample_ok = math.isclose(float(val), expected_fs, abs_tol=1)
                    if sep and key == 'if_hz':
                        if_ok = math.isclose(float(val), expected_fi, abs_tol=1)
                    if sep and key == 'recording_file' and recording is not None:
                        if Path(val.strip()).name != Path(recording).name:
                            return False
                    continue
                record = next(csv.reader([line]))
                if not record or not any(field.strip() for field in record):
                    continue
                if len(record) == 1 and record[0] in {f'[{s}]' for s in REQUIRED_SECTIONS}:
                    section = record[0][1:-1]
                    sections.add(section)
                    header = None
                    continue
                if section is None:
                    return False
                if header is None:
                    header = record
                    continue
                if len(record) != len(header):
                    return False
                counts[section] += 1
                if section == 'SUMMARY':
                    row = dict(zip(header, record))
                    if not (math.isclose(float(row['integration_time_ms']), float(tint), abs_tol=0.00001) and
                            math.isclose(float(row['time_offset_ms']), float(toff), abs_tol=0.00001)):
                        summary_ok = False
                    if row['code_type'] == 'PRN':
                        found_prns.add(int(row['code_id']))
                    elif row['code_type'] == 'KASAMI':
                        found_kasami.add(int(row['code_id']))
        if values and enabled:
            requested = _requested_prns(values['-prn'] if enabled.get('-prn', False) else '1')
            if found_prns != set(requested):
                return False
            if (found_kasami == {requested[0]}) != bool(enabled.get('-wm', False)):
                return False
            if found_kasami and found_kasami != {requested[0]}:
                return False
        return (sections == REQUIRED_SECTIONS and all(counts.values()) and summary_ok and sample_ok and if_ok)
    except (OSError, ValueError, KeyError, OverflowError, csv.Error):
        return False


def recording_too_short(job, values, enabled):
    """Length check only for GNU Radio complex64 (float32 I/Q = 8 B/sample)."""
    if (not enabled.get('-sdr', False) or values.get('-sdr', '').lower() != 'gnuradio'
            or job.source.suffix.lower() != '.c64'):
        return False
    try:
        fs_mhz = float(values['-f']) if enabled.get('-f', False) else 16.368
        required = math.ceil(fs_mhz * 1e6 * (float(job.tint) + float(job.toff)) / 1000) * 8
        return job.source.stat().st_size < required
    except (OSError, ValueError, KeyError):
        return False


def batch_command(script, values, enabled, job, destination, command_builder):
    vals = dict(values)
    flags = dict(enabled)
    vals['-tint'], vals['-toff'] = job.tint, job.toff
    flags.update({'-tint': True, '-toff': True, '-csv': True, '-np': True,
                  '-p': False, '-l': False, '-3d': False, '-h': False})
    return command_builder(script, vals, flags, str(job.source), csv_override=destination)


def run_batch(config, command_builder, on_progress=None, on_output=None,
              set_process=None, stop_event=None, force=None):
    """Process jobs sequentially; per-folder logs + append-only root summary."""
    root, output_root, sources, pairs, jobs = prepare_batch(config)
    script = Path(str(config.get('script', '')).strip()).expanduser()
    if not script.is_absolute():
        script = Path(__file__).resolve().parent / script
    if not script.is_file():
        raise ValueError(f'Acquisition script not found: {script}')
    values = config.get('values', {})
    enabled = config.get('enabled', {})
    for flag in ('-sig', '-prn', '-f', '-fi', '-d', '-sdr'):
        if enabled.get(flag, False) and not str(values.get(flag, '')).strip():
            raise ValueError(f'Enabled argument {flag} has no value.')
    first_prn = _requested_prns(values.get('-prn', '1') if enabled.get('-prn', False) else '1')[0]
    if enabled.get('-wm', False) and first_prn not in (1, 3, 7):
        raise ValueError('Kasami lookup is hardcoded for reference PRN 1, 3, or 7 in this acquisition version.')
    should_overwrite = bool(config['batch'].get('overwrite', False)) if force is None else force
    stop_event = stop_event or threading.Event()
    run_id = datetime.now().strftime('%Y%m%dT%H%M%S') + '_' + uuid.uuid4().hex[:6]
    output_root.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(output_root).free < 500 * 1024**2 and on_output:
        on_output('WARNING: Less than 500 MiB free in the output filesystem.\n')
    snapshot = dict(config)
    snapshot['batch_run_id'] = run_id
    snapshot['batch_acquisition_script'] = str(script)
    snapshot_path = output_root / f'batch_settings_{run_id}.json'
    snapshot_path.write_text(json.dumps(snapshot, indent=2) + '\n', encoding='utf-8')
    summary = output_root / 'batch_summary.csv'
    counts = {'SUCCESS': 0, 'FAILED': 0, 'INVALID_OUTPUT': 0,
              'SKIPPED_EXISTING': 0, 'SKIPPED_SHORT': 0, 'STOPPED': 0}
    with summary.open('a', encoding='utf-8', newline='') as summary_file:
        writer = csv.DictWriter(summary_file, fieldnames=SUMMARY_FIELDS)
        if summary_file.tell() == 0:
            writer.writeheader()
        for index, job in enumerate(jobs, 1):
            if stop_event.is_set():
                break
            job.target.parent.mkdir(parents=True, exist_ok=True)
            log_path = job.target.parent / 'acquisition.log'
            started = datetime.now().astimezone().isoformat(timespec='seconds')
            begin = time.monotonic()
            code = None
            remark = ''
            command = []
            temp = None
            if not should_overwrite and job.target.exists() and validate_csv(
                    job.target, job.tint, job.toff, job.source, values, enabled):
                status = 'SKIPPED_EXISTING'
                remark = 'Existing CSV passed structural and time-window checks.'
            elif recording_too_short(job, values, enabled):
                status = 'SKIPPED_SHORT'
                remark = 'Input shorter than requested time window (GNU Radio complex64 assumption).'
            else:
                temp = job.target.parent / ('.' + job.target.stem + '.' + uuid.uuid4().hex[:8] + '.tmp.csv')
                command = batch_command(str(script), values, enabled, job, str(temp), command_builder)
                status = 'FAILED'
            with log_path.open('a', encoding='utf-8') as log:
                log.write(f'\n=== RUN {run_id} JOB {index}/{len(jobs)} ===\n')
                log.write(f'Input: {job.source}\nOutput: {job.target}\nTint: {job.tint} ms; Toff: {job.toff} ms\n')
                log.write(f'Start: {started}\n')
                log.write(f'Command: {shlex.join(command) if command else "(not executed)"}\n')
                if command:
                    try:
                        process = subprocess.Popen(command, cwd=Path(__file__).resolve().parent,
                                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                   text=True, errors='replace', bufsize=1)
                        if set_process:
                            set_process(process)
                        if stop_event.is_set() and process.poll() is None:
                            process.terminate()
                        assert process.stdout is not None
                        for line in process.stdout:
                            log.write(line)
                            if on_output:
                                on_output(line)
                        code = process.wait()
                        if stop_event.is_set():
                            status = 'STOPPED'
                        elif code != 0:
                            remark = f'Acquisition exited with status {code}'
                        elif not validate_csv(temp, job.tint, job.toff, job.source, values, enabled):
                            status = 'INVALID_OUTPUT'
                            remark = 'Missing or malformed CSV sections, or wrong acquisition window.'
                        else:
                            os.replace(temp, job.target)
                            status = 'SUCCESS'
                    except OSError as exc:
                        remark = str(exc)
                    finally:
                        if set_process:
                            set_process(None)
                        if temp is not None:
                            temp.unlink(missing_ok=True)
                counts[status] += 1
                ended = datetime.now().astimezone().isoformat(timespec='seconds')
                duration = round(time.monotonic() - begin, 3)
                log.write(f'End: {ended}; Duration: {duration}s; Exit: {code}; Status: {status}\n')
                if remark:
                    log.write(f'Remark: {remark}\n')
            writer.writerow(dict(run_id=run_id, job=index, source=str(job.source),
                                 output=str(job.target), tint_ms=job.tint, toff_ms=job.toff,
                                 status=status, started=started, ended=ended, duration_s=duration,
                                 exit_code=code if code is not None else '',
                                 command=shlex.join(command) if command else '', remark=remark))
            summary_file.flush()
            if on_progress:
                on_progress(index, len(jobs), job, status, counts)
    return {'run_id': run_id, 'counts': counts, 'total_jobs': len(jobs),
            'stopped': stop_event.is_set(), 'summary': str(summary), 'snapshot': str(snapshot_path)}
