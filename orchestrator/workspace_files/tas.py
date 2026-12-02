"""CelesteTAS inputs: explicit parsing, source cursors and simulator conversion.

No game/config commands are executed. Run this module with --help to prepare a
bounded JSON plan from a selected region of a .tas file.

Feather/analog lines (`F,angle[,magnitude]`) are converted with the AnalogMode in
effect (an `AnalogMode, Precise` line in the selected region changes it; default
Ignore), using the same arithmetic as CelesteTAS (AnalogHelper, MIT licence): the
result is the raw stick value written to the game, `A:x:y` in this project's
celeste_ai format. Such frames can only be executed as celeste_ai (see window's
input_format); the celeste_tas format remains digital.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from decimal import Decimal
import math
from pathlib import Path
import re
import struct

FORMATS = ('celeste_ai', 'celeste_tas')
TAS_KEYS = frozenset('LRUDJKXCZVGHSQNO')
# CelesteTAS bindings in this project's letters: J is jump+confirm, X dash+talk+cancel, C dash2+cancel,
# N journal+talk, S pause, O confirm (Q quick restart is not simulated)
SIM_KEYS = {'L':'L', 'R':'R', 'U':'U', 'D':'D', 'J':'J,C', 'K':'K',
            'X':'X,T,B', 'C':'Y,B', 'Z':'Z', 'V':'V', 'G':'G', 'H':'G', 'S':'P', 'O':'C', 'N':'N,T'}
# the controller's preset simulate tool takes gameplay keys only: menu sides of the bindings are left out there
GAMEPLAY_SIM_KEYS = {'L':'L', 'R':'R', 'U':'U', 'D':'D', 'J':'J', 'K':'K',
                     'X':'X,T', 'C':'Y', 'Z':'Z', 'V':'V', 'G':'G'}
MAX_SOURCE_FRAMES = 1_000_000
_METADATA = re.compile(r'^(ChapterTime|FileTime):\s*\d[\d:.]*(?:\(\d+\))?\s*$', re.I)
_ANALOG_MODE = re.compile(r'^Analog(?:ue)?Mode[\s,]+(\w+)\s*$', re.I)
_COMMAND = re.compile(r'^(StunPause|EndStunPause|StunPauseMode|SkipInput|SkipAutoInput|SaveAndQuitReenter)\b[\s,]*(.*)$', re.I)
SAVE_QUIT_WIPE_FRAMES = 31     # SaveAndQuitReenter: the frames after confirming Save & Quit until the level exits
ANALOG_MODES = ('Ignore', 'Circle', 'Square', 'Precise')

# CelesteTAS AnalogHelper constants
_DEAD_ZONE = 0.239532471
_AMP_LOWER_BOUND = None   # float32(0.25 * (1 - DeadZone)^2), set below
_LOWER_BOUND = 7849


def _f32(value):
    """Round to IEEE single precision (C# float)."""
    return struct.unpack('<f', struct.pack('<f', value))[0]


_AMP_LOWER_BOUND = _f32(0.25 * (1 - _DEAD_ZONE) * (1 - _DEAD_ZONE))


def _float_text(value):
    """Shortest round-trip text of a single, like C# float.ToString(InvariantCulture)
    (fixed notation for 1e-5 <= |value| < 1e15, otherwise E notation)."""
    for digits in range(1, 10):
        text = f'{value:.{digits}g}'
        if _f32(float(text)) == value:
            break
    if 'e' in text and 1e-5 <= abs(value) < 1e15:
        text = format(Decimal(text), 'f')
    return text.replace('e', 'E')


def _round_even(value):
    return int(round(value))      # Python rounds half to even, like Math.Round(double)


def _round_away(value):
    return int(math.floor(abs(value) + 0.5)) * (1 if value >= 0 else -1)


def _precise(x, y, precision, upper_bound):
    if y < 1e-10:
        return upper_bound, 0
    approx = y / x
    multip = x / y
    upperl = upper_bound / 32767
    least = approx
    ret_x, ret_y = upper_bound, 0
    sy = _LOWER_BOUND
    while True:
        ys = sy / 32767 - _DEAD_ZONE
        xx = min(_DEAD_ZONE + multip * ys, upperl)
        sx = math.floor(xx * 32767)
        xs = sx / 32767 - _DEAD_ZONE
        error = abs(ys / xs - approx)
        if xs * xs + ys * ys >= _AMP_LOWER_BOUND and (error < least or error <= precision):
            least, ret_x, ret_y = error, sx, sy
        if sx < upper_bound:
            sx += 1
            xs = sx / 32767 - _DEAD_ZONE
            error = abs(ys / xs - approx)
            if xs * xs + ys * ys >= _AMP_LOWER_BOUND and (error < least or error <= precision):
                least, ret_x, ret_y = error, sx, sy
        if xx >= upperl:
            break
        sy += 1
    return ret_x, ret_y


def _feather(x, y, precision, upper_limit, mode):
    if x < 0:
        rx, ry = _feather(-x, y, precision, upper_limit, mode)
        return -rx, ry
    if y < 0:
        rx, ry = _feather(x, -y, precision, upper_limit, mode)
        return rx, -ry
    if x < y:
        rx, ry = _feather(y, x, precision, upper_limit, mode)
        return ry, rx
    to_short = lambda f: _round_even((f * (1.0 - _DEAD_ZONE) + _DEAD_ZONE) * 32767)
    if mode in ('Ignore', 'Circle'):
        sx, sy = to_short(x), to_short(y)
    elif mode == 'Square':
        divisor = max(abs(x), abs(y))
        if divisor == 0:                # C#: 0/0 = NaN, and (short)Math.Round(NaN) is 0
            x = y = float('nan')
            sx = sy = 0
        else:
            x, y = _f32(x / divisor), _f32(y / divisor)
            sx, sy = to_short(x), to_short(y)
    else:
        upper_bound = _round_away(min(max(_f32(upper_limit * 32767), _LOWER_BOUND), 32767))
        sx, sy = _precise(x, y, precision, upper_bound)
    if mode == 'Ignore':
        return x, y
    return (_f32(max(sx / 32767.0 - _DEAD_ZONE, 0.0) / (1 - _DEAD_ZONE)),
            _f32(max(sy / 32767.0 - _DEAD_ZONE, 0.0) / (1 - _DEAD_ZONE)))


def feather_vector(angle, magnitude=1.0, mode='Ignore'):
    """Stick value CelesteTAS writes for `F,angle,magnitude` under AnalogMode `mode`
    (angle clockwise from up, as in CelesteTAS). Returns single-precision (x, y), y up."""
    if mode not in ANALOG_MODES:
        raise ValueError(f'AnalogMode must be one of {ANALOG_MODES}')
    angle = _f32(min(max(float(angle), 0.0), 360.0))
    magnitude = _f32(min(max(float(magnitude), 0.0), 1.0))
    if angle == 0.0:
        precision = _f32(1e-6)
    else:
        match = re.search(r'\d+\.(\d*)', _float_text(angle))
        digits = len(match.group(0)) if match else 0
        precision = _f32(float(f'0.5E-{digits + 2}'))
    cardinal = {0.0: (0.0, 1.0), 90.0: (1.0, 0.0), 180.0: (0.0, -1.0), 270.0: (-1.0, 0.0), 360.0: (0.0, 1.0)}
    if angle in cardinal:
        x, y = cardinal[angle]
    else:
        x, y = _f32(math.sin(angle / 180.0 * math.pi)), _f32(math.cos(angle / 180.0 * math.pi))
    if mode != 'Precise':
        x, y = _f32(x * magnitude), _f32(y * magnitude)
    return _feather(x, y, precision, magnitude, mode)


def _stick_text(value):
    return 'A:' + ':'.join(_float_text(v) if v != 0 else '0' for v in value)


def stick_token(angle, magnitude=1.0, mode='Ignore'):
    """celeste_ai token (`A:x:y`) for a CelesteTAS `F,angle,magnitude` under `mode`."""
    return _stick_text(feather_vector(angle, magnitude, mode))


def _expand_source_line(content, mode, max_frames):
    """One .tas action line → per-frame keys; `F` becomes `F:x:y` (raw stick under `mode`)."""
    tokens = [token.strip() for token in content.split(',')]
    if not re.fullmatch(r'\d+', tokens[0]):
        raise ValueError(f'TAS segment must start with a frame count: {content!r}')
    count, keys, stick, i = int(tokens[0]), [], None, 1
    while i < len(tokens):
        token = tokens[i].upper()
        i += 1
        if not token:
            continue
        if token == 'F':
            angle, magnitude = 0.0, 1.0
            if i < len(tokens) and re.fullmatch(r'[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?', tokens[i]):
                angle = float(tokens[i]); i += 1
                if i < len(tokens) and re.fullmatch(r'[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?', tokens[i]):
                    magnitude = float(tokens[i]); i += 1
            stick = feather_vector(angle, magnitude, mode)
            continue
        if len(token) != 1 or token not in TAS_KEYS:
            raise ValueError(f'Unsupported TAS input {content!r}; supported: digital keys {"".join(sorted(TAS_KEYS))} and F feather lines. '
                             'A/M direction channels and P/custom bindings are not implemented.')
        keys.append(token)
    keys = list(dict.fromkeys(keys))
    if stick is not None:
        if set(keys) & set('LRUD'):
            raise ValueError(f'F together with L/R/U/D on one line is not supported: {content!r}')
        keys.append(_stick_text(stick).replace('A:', 'F:', 1))
    if count > max_frames:
        raise ValueError(f'TAS input exceeds {max_frames} frames')
    return [','.join(keys)] * count


def check_format(value):
    if value not in FORMATS:
        raise ValueError(f'input_format must be one of {FORMATS}, got {value!r}')
    return value


def expand(inputs, max_frames=MAX_SOURCE_FRAMES):
    """Return per-frame TAS keys. Unsupported commands/analog modes fail explicitly."""
    if not isinstance(inputs, list) or not inputs:
        raise ValueError('TAS inputs must be a nonempty list of frame-count segments')
    frames = []
    for segment in inputs:
        if not isinstance(segment, str):raise ValueError('TAS segment must be text')
        head, _, keys = segment.partition(',')
        if not re.fullmatch(r'\s*\d+\s*', head):
            raise ValueError(f'TAS segment must start with a frame count: {segment!r}')
        count = int(head)
        tokens = [key.strip().upper() for key in keys.split(',') if key.strip()]
        if any(len(key) != 1 or key not in TAS_KEYS for key in tokens):
            raise ValueError(f'Unsupported TAS input {segment!r}; supported digital keys: {"".join(sorted(TAS_KEYS))}. '
                             'F/analog modes, A/M direction channels and P/custom bindings are not implemented.')
        if len(frames) + count > max_frames:raise ValueError(f'TAS input exceeds {max_frames} frames')
        frames.extend([','.join(dict.fromkeys(tokens))] * count)
    if not frames:raise ValueError('TAS input contains no frames')
    return frames


def compress(frames):
    out = []
    for keys in frames:
        if out and out[-1][1] == keys:out[-1][0] += 1
        else:out.append([1, keys])
    return [str(count) + (',' + keys if keys else '') for count, keys in out]


def _restore_press_edges(keys_per_frame, letters_per_frame, keys_map):
    """CelesteTAS binds Talk to two buttons (X and N), Confirm to two (J and O) and Cancel to two (X and C); the
    game sees a press whenever one of a virtual button's own buttons goes down, even while another one is held.
    celeste_ai has a single T, C and B, which only press when they go down. Where one TAS key goes down while
    another key of the same game button was held the frame before, release the letter on that previous frame so
    the press lands on the same frame as in CelesteTAS (only whether that game button is held on that one frame
    differs). If the previous frame is itself such a press, both cannot be expressed: that frame keeps its press
    and the later one is lost. Returns the frames (window-relative) whose press could not be expressed."""
    sources = {}
    for key, letters in keys_map.items():
        for letter in letters.split(','):
            sources.setdefault(letter, set()).add(key)
    lost = []
    for letter, nodes in sources.items():
        if len(nodes) < 2:
            continue
        previous, previous_pressed = set(), False
        for index, keys in enumerate(keys_per_frame):
            pressed = bool((keys & nodes) - previous)
            if pressed and index and letter in letters_per_frame[index - 1]:
                if previous_pressed:
                    lost.append(index)
                else:
                    letters_per_frame[index - 1].remove(letter)
            previous, previous_pressed = keys, pressed
    return sorted(set(lost))


def frames_to_sim(frames, keys_map=None, lost=None):
    """Per-frame TAS keys (as produced by expand or load) → celeste_ai segments with the same game bindings
    (J also confirms, X also talks and cancels, S pauses, O confirms ...). `F:x:y` becomes the raw stick `A:x:y`;
    keys the map cannot express (Q quick restart) are refused, never dropped. Presses of a game button bound to
    two TAS keys land on the same frames as in CelesteTAS (see _restore_press_edges); a list passed as `lost`
    receives the frames whose press could not be expressed."""
    return compress(_sim_frames(frames, keys_map, lost))


def _sim_frames(frames, keys_map=None, lost=None):
    keys_map = SIM_KEYS if keys_map is None else keys_map
    keys_per_frame, letters_per_frame, sticks = [], [], []
    for frame in frames:
        keys = frame.split(',') if frame else []
        stick = [key for key in keys if key.startswith('F:')]
        keys = [key for key in keys if not key.startswith('F:')]
        unsupported = set(keys) - keys_map.keys()
        if unsupported:
            raise ValueError(f'Simulator cannot reproduce TAS keys {sorted(unsupported)}; no prediction was run')
        keys_per_frame.append(set(keys))
        letters_per_frame.append(list(dict.fromkeys(letter for key in keys for letter in keys_map[key].split(','))))
        sticks.append(['A:' + stick[0][2:]] if stick else [])
    missed = _restore_press_edges(keys_per_frame, letters_per_frame, keys_map)
    if lost is not None:
        lost.extend(missed)
    return [','.join(letters + stick) for letters, stick in zip(letters_per_frame, sticks)]


def to_sim(inputs, max_frames=MAX_SOURCE_FRAMES):
    """For the controller's preset simulate tool: gameplay keys only; menu keys are refused, never silently discarded."""
    return frames_to_sim(expand(inputs, max_frames), GAMEPLAY_SIM_KEYS)


def load(path, start_line=1, end_line=None, analog_mode='Ignore'):
    """Read an explicitly selected source region. Read/Set/console are NOT executed.
    AnalogMode lines are honoured (they only change how F lines are converted);
    analog_mode is the mode in effect before start_line (CelesteTAS starts with Ignore)."""
    path = Path(path)
    if type(start_line) is not int or start_line < 1:raise ValueError('start_line must be >= 1')
    if end_line is not None and (type(end_line) is not int or end_line < start_line):raise ValueError('invalid end_line')
    with path.open('rb') as stream:raw = stream.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:raise ValueError('TAS source exceeds 8 MiB')
    frames, lines, metadata = [], [], []
    mode = analog_mode
    if mode not in ANALOG_MODES:raise ValueError(f'analog_mode must be one of {ANALOG_MODES}')
    stun, stun_mode = None, 'Input'

    def stun_cycle(state):
        # CelesteTAS StunPause (Input mode): 1,S,N then 10 frames confirming, keeping jump keys held like the previous frame;
        # the inserted frames are located at the StunPause line, numbered in insertion order
        last = set(frames[-1].split(',')) if frames else set()
        hold = 'J,K' if {'J', 'K'} <= last else 'J' if 'J' in last else 'K,O' if 'K' in last else 'O'
        cycle = ['S,N'] + [hold] * 10
        frames.extend(cycle)
        lines.extend((state['line'], state['inserted'] + index) for index in range(len(cycle)))
        state['inserted'] += len(cycle)
    for line_number, text in enumerate(raw.decode('utf-8-sig').splitlines(), 1):
        if line_number < start_line or (end_line is not None and line_number > end_line):continue
        content = text.split('#', 1)[0].strip()
        if not content:continue
        if _METADATA.fullmatch(content):
            metadata.append({'line':line_number, 'text':content});continue
        analog = _ANALOG_MODE.fullmatch(content)
        if analog:
            mode = next((name for name in ANALOG_MODES if name.lower() == analog.group(1).lower()), None)
            if mode is None:raise ValueError(f'{path.name}:{line_number}: unknown AnalogMode {analog.group(1)!r}')
            metadata.append({'line':line_number, 'text':content, 'analog_mode':mode});continue
        command = _COMMAND.fullmatch(content)
        if command:
            name, args = command.group(1).lower(), [a.strip() for a in re.split(r'[\s,]+', command.group(2)) if a.strip()]
            where = f'{path.name}:{line_number}: '
            if name == 'stunpausemode':
                if not args or args[0].lower() not in ('input', 'simulate'):raise ValueError(where + 'StunPauseMode must be Input or Simulate')
                stun_mode = args[0].capitalize()
            elif name == 'stunpause':
                local = args[0].capitalize() if args else stun_mode
                if local == 'Simulate':raise ValueError(where + 'StunPause Simulate mode is not legal in-game input and is not supported')
                if local != 'Input':raise ValueError(where + 'StunPause mode must be Input or Simulate')
                if stun is not None:raise ValueError(where + 'nested StunPause is not allowed')
                stun = {'line':line_number, 'offset':2, 'skip_next':False, 'skip_frames':0, 'skip_wait':0, 'inserted':0}
                stun_cycle(stun)
            elif name == 'endstunpause':
                if stun is None:raise ValueError(where + 'EndStunPause without StunPause')
                stun = None
            elif name in ('skipinput', 'skipautoinput'):
                if stun is None:raise ValueError(where + 'SkipInput outside StunPause is not supported')
                if not args:
                    stun.update(skip_next=True, skip_frames=0, skip_wait=0)
                else:
                    if not args[0].isdigit() or int(args[0]) <= 0 or (len(args) > 1 and not args[1].isdigit()):
                        raise ValueError(where + 'SkipInput takes a positive frame count and an optional wait')
                    stun.update(skip_next=False, skip_frames=int(args[0]), skip_wait=int(args[1]) if len(args) > 1 else 0)
            else:   # SaveAndQuitReenter: the 31 wipe frames after confirming Save & Quit; menus and loading are not frames here
                if stun is not None:raise ValueError(where + 'SaveAndQuitReenter inside StunPause is not supported')
                frames.extend([''] * SAVE_QUIT_WIPE_FRAMES)
                lines.extend((line_number, index) for index in range(SAVE_QUIT_WIPE_FRAMES))
                metadata.append({'line':line_number, 'text':content, 'save_quit_reenter':len(frames)})
            continue
        try:part = _expand_source_line(content, mode, MAX_SOURCE_FRAMES - len(frames))
        except ValueError as exc:
            raise ValueError(f'{path.name}:{line_number}: {exc}. Select input lines explicitly; commands are not run.') from exc
        if stun is None or stun['skip_next']:
            if stun is not None:stun['skip_next'] = False
            frames.extend(part)
            lines.extend((line_number, offset) for offset in range(len(part)))
        else:
            for offset, keys in enumerate(part):      # CelesteTAS AutoInput cycle of 2 frames
                if stun['skip_frames'] > 0:
                    stun['skip_wait'] -= 1
                    if stun['skip_wait'] == -1:
                        stun['offset'] += stun['skip_frames']
                        stun.update(skip_frames=0, skip_wait=0)
                if stun['offset'] == 0:
                    stun_cycle(stun)
                    stun['offset'] = 2
                frames.append(keys)
                lines.append((line_number, offset))
                stun['offset'] -= 1
        if len(frames) > MAX_SOURCE_FRAMES:raise ValueError(f'TAS input exceeds {MAX_SOURCE_FRAMES} frames')
    if not frames:raise ValueError('Selected TAS region has no input frames')
    if stun is not None:raise ValueError(f'{path.name}:{stun["line"]}: StunPause without EndStunPause in the selected region')
    return {'frames':frames, 'locations':lines, 'source':str(path),
            'sha256':hashlib.sha256(raw).hexdigest(), 'metadata':metadata,
            'start_line':start_line, 'end_line':end_line, 'analog_mode':mode}


def window(document, offset=0, count=600, input_format='celeste_tas'):
    """A plan window consumes no game frames; the agent explicitly submits it to act.
    input_format='celeste_ai' converts the window like frames_to_sim (needed for F lines)."""
    frames = document['frames']
    check_format(input_format)
    if type(offset) is not int or not 0 <= offset < len(frames):raise ValueError('offset outside source frames')
    if type(count) is not int or not 1 <= count <= MAX_SOURCE_FRAMES:raise ValueError('count must be positive and bounded')
    selected = frames[offset:offset + count]
    # Save & Quit, then continue the save: menus and loading are done in the game, so a window ends at the boundary
    boundary = next((item['save_quit_reenter'] for item in document.get('metadata', [])
                     if item.get('save_quit_reenter') is not None and offset < item['save_quit_reenter'] < offset + len(selected)), None)
    if boundary is not None:
        selected = frames[offset:boundary]
    lost = []
    if input_format == 'celeste_ai':
        # convert with the frames around the window: a press on the first frame of the next window releases its
        # button on this window's last frame, and whether this window's first frame can press depends on the two
        # frames before it (see _restore_press_edges)
        before = min(offset, 2)
        context = frames[offset - before:offset + len(selected) + 1]
        converted = _sim_frames(context, lost=lost)
        lost = [index - before for index in lost if before <= index < before + len(selected)]
        inputs = compress(converted[before:before + len(selected)])
    elif any('F:' in frame for frame in selected):
        raise ValueError('This window contains feather/analog frames; use input_format="celeste_ai" (raw stick A:x:y)')
    else:
        inputs = compress(selected)
    source_extra = {'save_quit_reenter':True} if boundary is not None else {}
    if lost:   # two presses of one game button on consecutive frames from different TAS keys: the later one is lost
        source_extra['lost_presses'] = [list(document['locations'][offset + index]) for index in lost]
    return {'input_format':input_format, 'inputs':inputs,
            'input_source':{**source_extra, 'path':document['source'], 'sha256':document['sha256'], 'offset':offset,
                            'total':len(frames), 'start_line':document['start_line'], 'end_line':document['end_line'],
                            'following_location':list(document['locations'][offset+len(selected)]) if offset+len(selected)<len(frames) else None,
                            'locations':[list(item) for item in document['locations'][offset:offset + len(selected)]]}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path');parser.add_argument('--start-line', type=int, default=1)
    parser.add_argument('--end-line', type=int);parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--count', type=int, default=600);parser.add_argument('--out', required=True)
    parser.add_argument('--analog-mode', default='Ignore', choices=ANALOG_MODES,
                        help='AnalogMode in effect before --start-line (AnalogMode lines inside the region still apply)')
    parser.add_argument('--input-format', default='celeste_tas', choices=FORMATS,
                        help='celeste_ai converts the window (required for F feather lines)')
    args = parser.parse_args()
    plan = window(load(args.path, args.start_line, args.end_line, args.analog_mode), args.offset, args.count, args.input_format)
    Path(args.out).write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'plan':args.out, 'input_source':{key:value for key,value in plan['input_source'].items() if key != 'locations'}}, ensure_ascii=False))


if __name__ == '__main__':main()
