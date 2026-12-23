"""Restart a stopped capture without overwriting its logical recording.

OBS writes unique attempts. Immutable sources and a replayable publication
journal maintain the cumulative media; a multi-file publication is not atomic.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import csv
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import uuid

from .purecut import _wav_header
from .recording_files import finished_movie
from .session_store import load_json, rename_directory, replace_file


class RecoveryError(RuntimeError):
    pass


MEDIA = ('video.mkv', 'audio.wav', 'audio_play.wav', 'frames.csv', 'segments.csv')
FIELDS = ('index', 'game_frame', 'chapter_ticks', 'obs_ts_ns')
SEG_FIELDS = ('segment', 'first_index', 'start_ts_ns', 'measured_ms', 'offset_ms', 'method')
BLOCK = 800 * 2 * 4
CLOSED_RECEIPT = 'capture_complete.json'
MAX_PCM_BYTES = 0xffffffff - 36  # RIFF header, not RF64.


def _root(saved):
    try:
        root = Path(saved['options']['dir']).resolve()
        ident = saved['id']
        if not isinstance(ident, str) or not ident:
            raise ValueError('missing session identity')
    except (KeyError, TypeError, ValueError) as exc:
        raise RecoveryError('Invalid recording identity') from exc
    return root


def _write(path, value):
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    with temporary.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    replace_file(temporary, path)


def _hash(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


@contextmanager
def hold_closed_media(capture, names):
    with ExitStack() as locks:
        for name in names:
            locks.enter_context(_closed_file(capture / name))
        yield


def record_closed_capture(saved, capture, plugin):
    """Only the owner observing a clean encoder exit may issue this receipt."""
    if plugin.get('state') != 'finished' or type(plugin.get('frames')) is not int:
        return
    capture = Path(capture).resolve()
    required = set(MEDIA) - (set() if saved['options']['audio_source'] == 'game_nrt' else {'audio_play.wav'})
    if any(not (capture / name).is_file() for name in required):
        return
    with hold_closed_media(capture, required):
        rows = list(_rows(capture / 'frames.csv'))
        play = sum(row[2] >= 0 for row in rows)
        if len(rows) != plugin['frames'] or _wave(capture / 'audio.wav')[1] != len(rows) * BLOCK:
            return
        if 'audio_play.wav' in required and _wave(capture / 'audio_play.wav')[1] != play * BLOCK:
            return
        _write(capture / CLOSED_RECEIPT, {'version': 1, 'session_id': saved['id'],
               'capture_dir': str(capture), 'frames': len(rows),
               'files': {name: _hash(capture / name) for name in required}})


def _clean_receipt(saved, source, relative, hashes, count, play, full_bytes, play_bytes):
    try:
        receipt = json.loads((source / CLOSED_RECEIPT).read_text(encoding='utf-8'))
        origin = _root(saved) if relative == 'base' else source
        return (receipt['version'] == 1 and receipt['session_id'] == saved['id']
                and Path(receipt['capture_dir']).resolve() == origin.resolve()
                and receipt['files'] == hashes and type(receipt['frames']) is int
                and receipt['frames'] == count and full_bytes == count * BLOCK
                and (play_bytes is None or play_bytes == play * BLOCK))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _inside(root, relative):
    if not isinstance(relative, str) or Path(relative).is_absolute():
        raise RecoveryError('Invalid recovery path')
    path = root / '.recovery' / relative
    # Do not follow junctions/symlinks back into a personal installation.
    current = path
    while current != root:
        if current.is_symlink() or (hasattr(current, 'is_junction') and current.is_junction()):
            raise RecoveryError('Recovery paths cannot contain links')
        if current.parent == current:
            raise RecoveryError('Recovery path escapes its recording')
        current = current.parent
    resolved = path.resolve()
    if (root / '.recovery').resolve() not in resolved.parents:
        raise RecoveryError('Recovery path escapes its recording')
    return resolved


def _load(saved):
    root = _root(saved)
    path = root / '.recovery' / 'ledger.json'
    if not path.exists():
        directory = root / '.recovery'
        if directory.exists() and any(child.name != 'recovery.lock' and child.name != 'base'
                                      and not child.name.startswith('base-work-') for child in directory.iterdir()):
            raise RecoveryError('Recovery ledger is missing; refusing to fall back to the cumulative media directory')
        return None
    try:
        ledger = json.loads(path.read_text(encoding='utf-8'))
        if ledger['version'] != 1 or ledger['session_id'] != saved['id']:
            raise ValueError('recording identity mismatch')
        if ledger['phase'] not in {'prepared', 'publishing', 'committed'}:
            raise ValueError('invalid recovery phase')
        if not isinstance(ledger['chunks'], list) or len(set(ledger['chunks'])) != len(ledger['chunks']):
            raise ValueError('duplicate capture sources')
        for relative in [*ledger['chunks'], ledger['active_capture']]:
            if not isinstance(relative, str) or not re.fullmatch(r'base|attempt-[0-9a-f]{32}', relative):
                raise ValueError('invalid capture source')
            _inside(root, relative)
        if ledger['active_capture'] not in ledger['chunks']:
            raise ValueError('unregistered active capture')
        if ledger.get('transaction'):
            _validate_transaction(root, saved, ledger['transaction'])
        if ledger['phase'] == 'publishing' and not ledger.get('transaction'):
            raise ValueError('missing publication journal')
        for name in ('published', 'prefix_summary'):
            summary = ledger.get(name)
            if summary is not None and (not isinstance(summary, dict) or type(summary.get('frames')) is not int
                    or summary['frames'] < 0 or type(summary.get('replays')) is not int
                    or not 0 <= summary['replays'] <= summary['frames']):
                raise ValueError('invalid prefix accounting')
        if ledger['phase'] == 'committed' and not ledger.get('published'):
            raise ValueError('missing committed accounting')
        if ledger.get('published_files'):
            _validate_transaction(root, saved, {'generation': ledger['published']['generation'],
                                  'summary': ledger['published'], 'files': ledger['published_files']})
        elif (ledger.get('published') or {}).get('frames', 0):
            raise ValueError('missing committed media hashes')
        return ledger
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RecoveryError('Recovery ledger is damaged or belongs to another recording; no files were overwritten') from exc


def _validate_transaction(root, saved, transaction):
    if not isinstance(transaction, dict) or not isinstance(transaction.get('files'), dict):
        raise RecoveryError('Invalid recovery publication journal')
    required = set(MEDIA) if saved['options']['audio_source'] == 'game_nrt' else set(MEDIA) - {'audio_play.wav'}
    if set(transaction['files']) != required:
        raise RecoveryError('Publication journal contains missing, unknown or unsafe file names')
    if not re.fullmatch(r'generation-[0-9a-f]{32}', transaction.get('generation', '')):
        raise RecoveryError('Invalid recovery generation')
    _inside(root, transaction['generation'])
    for digest in transaction['files'].values():
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise RecoveryError('Invalid publication digest')
    summary = transaction.get('summary')
    if (not isinstance(summary, dict) or type(summary.get('frames')) is not int or summary['frames'] <= 0
            or type(summary.get('replays')) is not int or not 0 <= summary['replays'] <= summary['frames']):
        raise RecoveryError('Invalid cumulative frame counts')


def capture_directory(saved):
    ledger = _load(saved)
    return _inside(_root(saved), ledger['active_capture']) if ledger else _root(saved)


def prefix_counts(saved):
    ledger = _load(saved)
    published = (ledger or {}).get('prefix_summary') or (ledger or {}).get('published') or {}
    return {key: int(published.get(key, 0)) for key in ('frames', 'replays')}


def storage_bytes(saved):
    """Bytes kept under .recovery, including any files left after cleanup."""
    total = 0
    for folder, _, names in os.walk(_root(saved) / '.recovery', followlinks=False):
        for name in names:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                pass
    return total


def replace_unstarted(saved):
    """Retire an empty prepared attempt whose start request never reached OBS.

    The caller has confirmed OBS is idle elsewhere. A fresh directory replaces
    the attempt in the ledger, so even a start that were delivered very late
    could never write into the directory used by the retried capture. The old
    empty directory stays on disk and is listed under unstarted_attempts."""
    root = _root(saved)
    with _lock(root):
        ledger = _load(saved)
        if not ledger or ledger['phase'] != 'prepared' or ledger['active_capture'] == 'base' or ledger.get('transaction'):
            raise RecoveryError('No unstarted recovery capture can be replaced')
        old = ledger['active_capture']
        if any(_inside(root, old).iterdir()):
            raise RecoveryError('The pending capture directory already contains files')
        attempt = 'attempt-' + uuid.uuid4().hex
        _inside(root, attempt).mkdir()
        ledger['chunks'][ledger['chunks'].index(old)] = attempt
        ledger['active_capture'] = attempt
        ledger['unstarted_attempts'] = [*ledger.get('unstarted_attempts', []), old]
        _write(root / '.recovery/ledger.json', ledger)
        return _inside(root, attempt)


@contextmanager
def _lock(root):
    directory = root / '.recovery'
    if directory.is_symlink() or (hasattr(directory, 'is_junction') and directory.is_junction()):
        raise RecoveryError('Recovery directory cannot be a link')
    directory.mkdir(parents=True, exist_ok=True)
    with _inside(root, 'recovery.lock').open('a+b') as stream:
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RecoveryError('Another recovery operation owns this recording') from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


@contextmanager
def _closed_file(path):
    if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
        raise RecoveryError('Capture sources cannot be links')
    if os.name != 'nt':
        yield
        return
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                  ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise RecoveryError(f'Capture file is still being written or cannot be read: {path.name}')
    try:
        yield
    finally:
        kernel.CloseHandle(handle)


def ffprobe_path(ffmpeg):
    """ffprobe beside the configured ffmpeg, otherwise the one on PATH."""
    program = Path(ffmpeg)
    beside = program.with_name('ffprobe.exe' if program.suffix.lower() == '.exe' else 'ffprobe')
    if beside.is_file():
        return str(beside)
    found = shutil.which('ffprobe')
    if not found:
        raise RecoveryError('Recording recovery requires ffprobe beside ffmpeg or on PATH')
    return found


def _ffprobe(probe, args, video, timeout):
    try:
        result = subprocess.run([probe, '-v', 'error', '-select_streams', 'v:0', *args, str(video)],
                                capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RecoveryError(f'Video prefix probe failed: {video}') from exc
    if result.returncode:
        raise RecoveryError(f'Cannot determine a valid video prefix: {video}')
    return result.stdout.decode('utf-8', 'replace'), result.stderr.decode('utf-8', 'replace').strip()


def _grid(lines, origin, time_base, video):
    """Timestamps → 60 fps frame indices; the recorder writes constant-rate video."""
    indices = []
    try:
        values = [int(line.split(',')[0]) for line in lines]
    except ValueError as exc:
        raise RecoveryError(f'Video timestamps are missing: {video}') from exc
    origin = min(values) if origin is None and values else origin
    for value in values:
        position = (value - origin) * time_base * 60
        index = round(position)
        if abs(position - index) > Fraction(1, 4):
            raise RecoveryError(f'Video timestamps are not on the 60 fps grid: {video}')
        indices.append(int(index))
    return indices, origin


def _probe(ffmpeg, video, *, decode=True, timeout=1800):
    """Profile, packet frame indices in decode order and, when decode is set, decoded frame indices.

    Only decode=True decodes the video. Packet timestamps come from demuxing and
    are enough to verify already-decoded material after a stream copy."""
    probe = ffprobe_path(ffmpeg)
    text, _ = _ffprobe(probe, ['-show_entries', 'stream=codec_name,width,height,pix_fmt,r_frame_rate,profile,level,time_base',
                               '-of', 'json'], video, timeout)
    try:
        stream = json.loads(text)['streams'][0]
        time_base = Fraction(stream.pop('time_base'))
        if Fraction(stream['r_frame_rate']) != 60 or time_base <= 0:
            raise ValueError('not a 60 fps video')
    except (ValueError, KeyError, IndexError, TypeError, ZeroDivisionError) as exc:
        raise RecoveryError(f'Cannot determine a valid video prefix: {video}') from exc
    text, packet_errors = _ffprobe(probe, ['-show_entries', 'packet=pts', '-of', 'csv=p=0'], video, timeout)
    packets, origin = _grid([line for line in text.splitlines() if line.strip()], None, time_base, video)
    frames, damaged = None, bool(packet_errors)
    if decode:
        text, frame_errors = _ffprobe(probe, ['-show_entries', 'frame=best_effort_timestamp', '-of', 'csv=p=0'],
                                      video, timeout)
        frames, _ = _grid([line for line in text.splitlines() if line.strip()], origin, time_base, video)
        damaged = damaged or bool(frame_errors)
    return {'profile': stream, 'packets': packets, 'frames': frames, 'damaged': damaged}


def video_prefix(packets, frames, limit, *, tail_suspect=False):
    """Largest stream-copy prefix that is exactly presentation frames 0..M-1.

    packets: frame indices in decode order; frames: indices that decoded. With
    B-frames a decode-order cut is exact only at a mini-GOP boundary, so M is
    the largest count whose first M packets are {0..M-1}, all decodable and at
    most limit (complete CSV/PCM rows). A file that ended prematurely may end
    in a partial packet, so its last packet is never used."""
    decoded = set(frames)
    contiguous = 0
    while contiguous in decoded:
        contiguous += 1
    bound = min(limit, contiguous, len(packets) - (1 if tail_suspect and packets else 0))
    best, seen, highest = 0, set(), -1
    for count, index in enumerate(packets[:max(bound, 0)], 1):
        if index < 0 or index in seen:
            break
        seen.add(index)
        highest = max(highest, index)
        if highest == count - 1:
            best = count
    return best, contiguous


def _run(ffmpeg, args, log):
    with log.open('wb') as stream:
        try:
            result = subprocess.run([ffmpeg, '-hide_banner', '-loglevel', 'warning', '-y', *args],
                                    stdout=stream, stderr=subprocess.STDOUT, timeout=1800)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RecoveryError(f'Media recovery failed; see {log}') from exc
    if result.returncode:
        raise RecoveryError(f'Media recovery failed (ffmpeg {result.returncode}); see {log}')


def _wave(path):
    with path.open('rb') as stream:
        head = stream.read(12)
        if head[:4] != b'RIFF' or head[8:] != b'WAVE':
            raise RecoveryError(f'Unsupported WAV: {path}')
        fmt = None
        while True:
            header = stream.read(8)
            if len(header) != 8:
                raise RecoveryError(f'Missing WAV data: {path}')
            name, size = header[:4], struct.unpack('<I', header[4:])[0]
            if name == b'fmt ':
                fmt = stream.read(size)
                if size & 1: stream.read(1)
            elif name == b'data':
                if fmt is None or len(fmt) < 16 or struct.unpack('<HHIIHH', fmt[:16]) != (3, 2, 48000, 384000, 8, 32):
                    raise RecoveryError('Recovery requires 48 kHz stereo float PCM')
                available = path.stat().st_size - stream.tell()
                if available > MAX_PCM_BYTES:
                    raise RecoveryError('PCM exceeds the supported RIFF WAV size limit; source files were preserved')
                return stream.tell(), min(size, available) if size else available
            else:
                stream.seek(size + (size & 1), 1)


def _copy_pcm(source, target, count):
    if count > MAX_PCM_BYTES:
        raise RecoveryError('PCM prefix exceeds the supported RIFF WAV size limit')
    offset, available = _wave(source)
    if available < count:
        raise RecoveryError('PCM prefix is shorter than the validated frame count')
    with source.open('rb') as src, target.open('wb') as dst:
        dst.write(_wav_header(count)); src.seek(offset)
        while count:
            block = src.read(min(count, 1024 * 1024))
            if not block: raise RecoveryError('PCM changed while recovering')
            dst.write(block); count -= len(block)


def _rows(path):
    with path.open(newline='', encoding='utf-8') as stream:
        if tuple(next(csv.reader([stream.readline()]), ())) != FIELDS:
            raise RecoveryError('Invalid frame CSV schema')
        expected = 0
        for line in stream:
            # fprintf commits complete records with a newline. A truncated
            # timestamp can still parse as an integer, so parsing is not enough.
            if not line.endswith('\n'):
                return
            try:
                row = next(csv.reader([line]))
                values = tuple(int(value) for value in row)
                if len(values) != 4 or values[2] < -2:
                    raise ValueError('invalid fields')
            except (ValueError, KeyError, TypeError, csv.Error):
                if any(later.strip() for later in stream):
                    raise RecoveryError('Frame CSV contains damaged interior rows')
                return
            if values[0] != expected:
                raise RecoveryError('Frame CSV index is not consecutive')
            expected += 1
            yield values


def _normalize(saved, relative, expected_hashes=None):
    root = _root(saved)
    source = _inside(root, relative)
    output = _inside(root, 'normalized/' + relative)
    files = [name for name in MEDIA if (source / name).is_file()]
    for name in files:
        _inside(root, relative + '/' + name)
    with ExitStack() as locks:
        for name in files:
            locks.enter_context(_closed_file(source / name))
        hashes = {name: _hash(source / name) for name in files}
        if expected_hashes is not None and hashes != expected_hashes:
            raise RecoveryError('An immutable capture source changed after validation')
        report_path = output / 'report.json'
        if report_path.exists():
            report = json.loads(report_path.read_text(encoding='utf-8'))
            if report['source_hashes'] != hashes:
                raise RecoveryError('An immutable capture source changed after validation')
            for name, digest in report['normalized_hashes'].items():
                if not (output / name).is_file() or _hash(output / name) != digest:
                    raise RecoveryError('Validated recovery prefix is damaged')
            return output, report
        if 'frames.csv' not in files:
            if files:
                raise RecoveryError('Capture has media but no frame ledger')
            return None, {'frames': 0, 'replays': 0, 'source': relative, 'source_hashes': hashes}
        count_csv = sum(1 for _ in _rows(source / 'frames.csv'))
        if count_csv == 0:
            return None, {'frames': 0, 'replays': 0, 'source': relative, 'source_hashes': hashes}
        needed = ('video.mkv', 'audio.wav', 'audio_play.wav') if saved['options']['audio_source'] == 'game_nrt' else ('video.mkv', 'audio.wav')
        if any(name not in files for name in needed):
            raise RecoveryError('Capture is missing required video or PCM files')
        if (source / 'video.mkv').stat().st_size == 0:
            # A killed encoder may never have flushed its first packet. There
            # is provably no complete video here, but earlier chunks can still
            # be recovered. Keep every source byte and report the lost tail.
            return None, {'frames': 0, 'replays': 0, 'source': relative, 'source_hashes': hashes,
                          'available_video_frames': 0, 'available_csv_rows': count_csv,
                          'unused_csv_rows': count_csv, 'reason': 'encoder produced no video packets',
                          'source_sizes': {name: (source / name).stat().st_size for name in files}}
        ffmpeg = saved['options']['ffmpeg']
        full_bytes = _wave(source / 'audio.wav')[1]
        play_bytes = _wave(source / 'audio_play.wav')[1] if 'audio_play.wav' in needed else None
        # Rows whose CSV line and PCM blocks are complete; the video then picks
        # an exact boundary within them.
        limit, ticks, play = min(count_csv, full_bytes // BLOCK), [], 0
        for row in _rows(source / 'frames.csv'):
            if len(ticks) >= limit or (row[2] >= 0 and play_bytes is not None and play >= play_bytes // BLOCK):
                break
            ticks.append(row[2])
            play += row[2] >= 0
        # Clean encoder completion is bound to these exact media bytes. Packet
        # timestamps still have to cover every CSV frame; otherwise decode.
        timeout = max(1800, count_csv // 20)
        clean = _clean_receipt(saved, source, relative, hashes, len(ticks), play, full_bytes, play_bytes)
        probed = _probe(ffmpeg, source / 'video.mkv', decode=not clean, timeout=timeout)
        clean = clean and not probed['damaged'] and sorted(probed['packets']) == list(range(count_csv))
        if probed['frames'] is None:
            if clean:
                probed['frames'] = list(range(count_csv))
            else:
                probed = _probe(ffmpeg, source / 'video.mkv', timeout=timeout)
        profile = probed['profile']
        count, contiguous = video_prefix(probed['packets'], probed['frames'], len(ticks), tail_suspect=probed['damaged'])
        play = sum(1 for tick in ticks[:count] if tick >= 0)
        if not count:
            raise RecoveryError('No complete audiovisual frame can be recovered')
        stage = _inside(root, 'normalize-work-' + uuid.uuid4().hex)
        stage.mkdir()
        _run(ffmpeg, ['-i', str(source / 'video.mkv'), '-map', '0:v:0', '-an', '-c:v', 'copy',
                     '-frames:v', str(count), str(stage / 'video.mkv')], stage / 'ffmpeg.log')
        checked = _probe(ffmpeg, stage / 'video.mkv', decode=False, timeout=timeout)
        if (checked['profile'] != profile or len(checked['packets']) != count
                or sorted(checked['packets']) != list(range(count))):
            raise RecoveryError('Recovered video prefix could not be verified')
        _copy_pcm(source / 'audio.wav', stage / 'audio.wav', count * BLOCK)
        if play_bytes is not None:
            _copy_pcm(source / 'audio_play.wav', stage / 'audio_play.wav', play * BLOCK)
        with (stage / 'frames.csv').open('w', newline='', encoding='utf-8') as stream:
            writer = csv.writer(stream); writer.writerow(FIELDS)
            for i, row in enumerate(_rows(source / 'frames.csv')):
                if i == count: break
                writer.writerow(row)
        with (stage / 'segments.csv').open('w', newline='', encoding='utf-8') as stream:
            writer = csv.DictWriter(stream, fieldnames=SEG_FIELDS); writer.writeheader()
            if 'segments.csv' in files:
                with (source / 'segments.csv').open(newline='', encoding='utf-8') as src:
                    for row in csv.DictReader(src):
                        try:
                            if int(row['first_index']) >= count: break
                            writer.writerow({name: row[name] for name in SEG_FIELDS})
                        except (KeyError, TypeError, ValueError):
                            raise RecoveryError('Invalid segment CSV')
        csv_path = source / 'frames.csv'
        with csv_path.open(encoding='utf-8') as csv_stream:
            nonempty_lines = sum(1 for line in csv_stream if line.strip())
        with csv_path.open('rb') as csv_stream:
            csv_stream.seek(max(0, csv_path.stat().st_size - 4096))
            tail = csv_stream.read().rsplit(b'\n', 1)[-1]
        decoded = len(probed['frames'])
        report = {'frames': count, 'replays': count - play, 'source': relative, 'profile': profile,
                  'source_hashes': hashes, 'validation': 'clean-encoder-packets' if clean else 'decoded',
                  'available_video_frames': decoded, 'available_csv_rows': count_csv,
                  'contiguous_video_frames': contiguous, 'video_packets': len(probed['packets']),
                  'video_ended_prematurely': probed['damaged'],
                  'unused_csv_rows': count_csv - count,
                  'unusable_csv_tail_rows': max(0, nonempty_lines - 1 - count_csv),
                  'unusable_csv_tail_bytes': len(tail),
                  'unused_video_frames': decoded - count, 'unused_full_pcm_bytes': full_bytes - count * BLOCK,
                  'unused_play_pcm_bytes': None if play_bytes is None else play_bytes - play * BLOCK,
                  'normalized_hashes': {name: _hash(stage / name) for name in MEDIA if (stage / name).exists()}}
        _write(stage / 'report.json', report)
        output.parent.mkdir(parents=True, exist_ok=True)
        rename_directory(stage, output)
        return output, report


def _publish(root, ledger, transaction, saved):
    _validate_transaction(root, saved, transaction)
    generation = _inside(root, transaction['generation'])
    for name, digest in transaction['files'].items():
        target = root / name
        if target.is_symlink() or (hasattr(target, 'is_junction') and target.is_junction()):
            raise RecoveryError('Cumulative media target cannot be a link')
        if target.exists() and _hash(target) == digest:
            continue
        source = _inside(root, transaction['generation'] + '/' + name)
        if not source.is_file() or _hash(source) != digest:
            raise RecoveryError('Publication candidate is damaged; immutable capture sources remain available')
        temporary = root / (name + '.recovery-' + uuid.uuid4().hex + '.tmp')
        with source.open('rb') as src, temporary.open('xb') as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        replace_file(temporary, target)
    # Completed movies from an older generation must not win finished_movie().
    # Move them into this generation with a same-volume rename: the original is
    # never deleted, and a crash leaves it either in place or fully archived.
    for name in ('gameplay.mp4', 'gameplay_pure.mp4', 'gameplay.mkv', 'gameplay_pure.mkv', 'recording.json'):
        target = root / name
        if target.is_symlink() or (hasattr(target, 'is_junction') and target.is_junction()):
            raise RecoveryError('Finished movie cannot be a link')
        if target.exists():
            archive = generation / ('previous-' + name)
            if archive.exists():
                # Possibly an incomplete copy from an interrupted older publisher;
                # keep it aside instead of trusting it as the backup.
                os.replace(archive, generation / f'previous-{name}.stale-{uuid.uuid4().hex}')
            os.replace(target, archive)
    ledger['published'] = transaction['summary']
    ledger['published_files'] = transaction['files']
    ledger['phase'] = 'committed'
    ledger['transaction'] = None
    _write(root / '.recovery/ledger.json', ledger)
    return ledger['published']


def _finalize(saved, ledger):
    root = _root(saved)
    if ledger.get('transaction'):
        return _publish(root, ledger, ledger['transaction'], saved)
    if ledger.get('phase') == 'committed' and ledger.get('published'):
        files = ledger.get('published_files') or {}
        if not files or all((root / name).is_file() and not (root / name).is_symlink()
                            and _hash(root / name) == digest for name, digest in files.items()):
            return ledger['published']
        ledger.update(phase='publishing', transaction={'generation': ledger['published']['generation'],
                      'summary': ledger['published'], 'files': files})
        _write(root / '.recovery/ledger.json', ledger)
        return _publish(root, ledger, ledger['transaction'], saved)
    previous_hashes = {row['source']: row['source_hashes']
                       for row in (ledger.get('published') or {}).get('recovery_history', [])}
    prefixes = [_normalize(saved, relative, previous_hashes.get(relative)) for relative in ledger['chunks']]
    useful = [(path, report) for path, report in prefixes if path is not None and report['frames']]
    if not useful:
        summary = {'frames': 0, 'replays': 0, 'prefix_frames': 0, 'boundaries': [],
                   'recovery_history': [report for _, report in prefixes]}
        ledger.update(published=summary, phase='committed')
        _write(root / '.recovery/ledger.json', ledger)
        return summary
    profile = useful[0][1]['profile']
    if any(report['profile'] != profile for _, report in useful):
        raise RecoveryError('Recovery video codec, dimensions, pixel format or frame rate do not match')
    frames = sum(report['frames'] for _, report in useful)
    replays = sum(report['replays'] for _, report in useful)
    if frames * BLOCK > MAX_PCM_BYTES:
        raise RecoveryError('Cumulative PCM exceeds the RIFF WAV limit (about 186 minutes); original captures were preserved')
    relative = 'generation-' + uuid.uuid4().hex
    generation = _inside(root, relative); generation.mkdir()
    concat = generation / 'concat.txt'
    # Paths are private generated ASCII names, but the recording root can contain apostrophes.
    concat.write_text(''.join("file '" + str(path / 'video.mkv').replace('\\', '/').replace("'", "'\\''") +
                              f"'\nduration {report['frames'] / 60:.12f}\n"
                              for path, report in useful), encoding='utf-8')
    ffmpeg = saved['options']['ffmpeg']
    _run(ffmpeg, ['-f', 'concat', '-safe', '0', '-i', str(concat), '-map', '0:v:0', '-c:v', 'copy',
                 str(generation / 'video.mkv')], generation / 'ffmpeg.log')
    # Every chunk was decoded once when its prefix was validated. The splice is
    # checked from packet timestamps (demux only): exactly one packet per frame
    # 0..frames-1, so no old frame lands between new B-frames and nothing is lost.
    packets = _probe(ffmpeg, generation / 'video.mkv', decode=False, timeout=max(1800, frames // 20))['packets']
    if len(packets) != frames or sorted(packets) != list(range(frames)):
        raise RecoveryError('Cumulative video frame count does not match its capture ledger')
    for name, count in [('audio.wav', frames), ('audio_play.wav', frames - replays)]:
        if name == 'audio_play.wav' and saved['options']['audio_source'] != 'game_nrt': continue
        with (generation / name).open('wb') as dst:
            dst.write(_wav_header(count * BLOCK))
            for path, _ in useful:
                offset, size = _wave(path / name)
                with (path / name).open('rb') as src:
                    src.seek(offset)
                    while size:
                        block = src.read(min(size, 1024 * 1024))
                        if not block: raise RecoveryError('Validated PCM source changed')
                        dst.write(block); size -= len(block)
    boundaries, index, segment = [], 0, 0
    with (generation / 'frames.csv').open('w', newline='', encoding='utf-8') as dst, \
            (generation / 'segments.csv').open('w', newline='', encoding='utf-8') as seg:
        writer = csv.writer(dst); writer.writerow(FIELDS)
        seg_writer = csv.DictWriter(seg, fieldnames=SEG_FIELDS); seg_writer.writeheader()
        for path, report in useful:
            if index:
                boundaries.append({'index': index, 'source': report['source']})
            for row in _rows(path / 'frames.csv'):
                writer.writerow((index + row[0], *row[1:]))
            with (path / 'segments.csv').open(newline='', encoding='utf-8') as src:
                for row in csv.DictReader(src):
                    row['segment'] = segment; segment += 1
                    row['first_index'] = index + int(row['first_index'])
                    seg_writer.writerow(row)
            index += report['frames']
    summary = {'frames': frames, 'replays': replays, 'prefix_frames': frames, 'boundaries': boundaries,
               'recovery_history': [report for _, report in prefixes], 'generation': relative,
               'recovery_bytes': storage_bytes(saved)}
    ledger['transaction'] = {'generation': relative, 'summary': summary,
                             'files': {name: _hash(generation / name) for name in MEDIA if (generation / name).exists()}}
    ledger['phase'] = 'publishing'
    _write(root / '.recovery/ledger.json', ledger)
    return _publish(root, ledger, ledger['transaction'], saved)


def finalize(saved):
    root = _root(saved)
    with _lock(root):
        ledger = _load(saved)
        return _finalize(saved, ledger) if ledger else None


def prune_finished(saved, generation, log):
    """Discard derived files after both movies and the session are published."""
    root = _root(saved)
    with _lock(root):
        current = load_json(root / 'session.json')
        ledger = _load(saved)
        published = (ledger or {}).get('published') or {}
        if (not isinstance(current, dict) or current.get('id') != saved['id']
                or current.get('state') != 'finished' or current.get('postprocess_pending')
                or not ledger or ledger['phase'] != 'committed' or ledger.get('transaction')
                or not generation or published.get('generation') != generation):
            raise RecoveryError('录制归属或发布状态已变化，跳过清理')
        for pure in (False, True) if published['frames'] > published['replays'] else (False,):
            movie = finished_movie(root, pure=pure)
            if movie is None or movie.is_symlink() or not movie.stat().st_size:
                raise RecoveryError('正式成片未就绪，跳过清理')
        if not all(_inside(root, f'{generation}/{name}').is_file() for name in ledger['published_files']):
            raise RecoveryError('当前发布代次缺少修复文件，跳过清理')

        def discard(relative, names, *, empty_directory=False):
            directory = _inside(root, relative)
            for name in names:
                try:
                    _inside(root, f'{relative}/{name}').unlink(missing_ok=True)
                except (OSError, RecoveryError) as exc:
                    log(f'[record] 清理 {relative}/{name} 失败：{exc}')
            if empty_directory and directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()

        for row in published.get('recovery_history', []):
            source = row['source']
            if source not in ledger['chunks']:
                continue
            if row.get('normalized_hashes'):
                relative = f'normalized/{source}'
                retired = f'{relative}-pruned'
                names = (*MEDIA, 'report.json', 'ffmpeg.log')
                try:
                    discard(retired, names, empty_directory=True)
                    cache, staging = _inside(root, relative), _inside(root, retired)
                    if cache.is_dir() and not staging.exists() and all(p.name in names for p in cache.iterdir()):
                        # Retire the complete cache before removing individual files.
                        rename_directory(cache, staging)
                        discard(retired, names, empty_directory=True)
                except (OSError, RecoveryError) as exc:
                    log(f'[record] 清理 {relative} 失败：{exc}')
            if (source != 'base' and row.get('validation') == 'clean-encoder-packets'
                    and not any(row.get(field) for field in ('unused_video_frames', 'unused_csv_rows',
                                'unused_full_pcm_bytes', 'unused_play_pcm_bytes',
                                'unusable_csv_tail_rows', 'unusable_csv_tail_bytes'))):
                try:
                    discard(source, ('gameplay.mp4',))
                except (OSError, RecoveryError) as exc:
                    log(f'[record] 清理 {source} 的中间成片失败：{exc}')
        for directory in (root / '.recovery').iterdir():
            if directory.name != generation and re.fullmatch(r'generation-[0-9a-f]{32}', directory.name):
                try:
                    discard(directory.name, (*MEDIA, 'concat.txt', 'ffmpeg.log'), empty_directory=True)
                except (OSError, RecoveryError) as exc:
                    log(f'[record] 清理 {directory.name} 失败：{exc}')
        remaining = storage_bytes(saved)
        if published.get('recovery_bytes') != remaining:
            published['recovery_bytes'] = remaining
            _write(root / '.recovery/ledger.json', ledger)
        return remaining


def prepare(saved):
    root = _root(saved)
    with _lock(root):
        ledger = _load(saved)
        if ledger is None:
            base = _inside(root, 'base')
            if not base.exists():
                stage = _inside(root, 'base-work-' + uuid.uuid4().hex); stage.mkdir()
                with ExitStack() as locks:
                    for name in MEDIA:
                        source = root / name
                        if source.is_file():
                            locks.enter_context(_closed_file(source))
                            shutil.copy2(source, stage / name)
                    if (root / CLOSED_RECEIPT).is_file():
                        shutil.copy2(root / CLOSED_RECEIPT, stage / CLOSED_RECEIPT)
                _write(stage / 'identity.json', {'session_id': saved['id']})
                rename_directory(stage, base)
            elif json.loads((base / 'identity.json').read_text(encoding='utf-8'))['session_id'] != saved['id']:
                raise RecoveryError('Existing recovery backup belongs to another recording')
            else:
                # The first ledger write may have failed before any attempt
                # started. Never reuse an older snapshot if the legacy capture
                # subsequently continued writing to the original root.
                with ExitStack() as locks:
                    for name in MEDIA:
                        source, backup = root / name, base / name
                        if source.exists() != backup.exists():
                            raise RecoveryError('Recording changed after the interrupted recovery snapshot')
                        if source.is_file():
                            locks.enter_context(_closed_file(source))
                            if _hash(source) != _hash(backup):
                                raise RecoveryError('Recording changed after the interrupted recovery snapshot; both versions were preserved')
            ledger = {'version': 1, 'session_id': saved['id'], 'chunks': ['base'],
                      'active_capture': 'base', 'phase': 'prepared'}
            _write(root / '.recovery/ledger.json', ledger)
        active = _inside(root, ledger['active_capture'])
        if ledger['phase'] == 'prepared' and ledger['active_capture'] != 'base' and not any((active / name).exists() for name in MEDIA):
            summary = ledger.get('prefix_summary') or ledger.get('published') or {}
        else:
            if ledger['active_capture'] == 'base' and not ledger.get('transaction'):
                _, report = _normalize(saved, 'base')
                summary = {'frames': report['frames'], 'replays': report['replays'],
                           'recovery_history': [report], 'boundaries': []}
            else:
                summary = _finalize(saved, ledger)
            # Publication mutates this in-memory ledger under the same lock.
            attempt = 'attempt-' + uuid.uuid4().hex
            _inside(root, attempt).mkdir()
            ledger['chunks'].append(attempt)
            ledger.update(active_capture=attempt, phase='prepared', prefix_summary=summary)
            _write(root / '.recovery/ledger.json', ledger)
        return {**summary, 'active_capture': str(_inside(root, ledger['active_capture'])),
                'capture_dir': str(_inside(root, ledger['active_capture'])), 'attempt_id': ledger['active_capture'],
                'prefix_frames': int(summary.get('frames', 0))}
