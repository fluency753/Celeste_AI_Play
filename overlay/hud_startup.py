"""Desktop HUD startup: resolve the current service and own one window per checkout."""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import hashlib
from http.client import HTTPException
import json
from pathlib import Path
import urllib.error
from urllib.parse import urlsplit
import urllib.request

from orchestrator.session_store import idle_anchor, latest_run, load_json

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PORTS = (47790, 47792)
HUD_PORT_IN_USE_EXIT = 3
HUD_TITLE = 'Celeste AI HUD'
PRIVATE_HUD_LAUNCH = 'private-launch'
PRIVATE_HUD_WINDOW = 'private-window'


def _instance_name(root, scope):
    digest = hashlib.sha256(str(root.resolve()).casefold().encode('utf-8')).hexdigest()[:20]
    return f'Local\\CelesteAIHud-{digest}' + (f'-{scope}' if scope else '')


def request_existing_hud(scope, *, root=ROOT):
    """Signal a same-checkout HUD owner without creating a new one."""
    factory = getattr(ctypes, 'WinDLL', None)
    if factory is None:
        return False
    kernel = factory('kernel32', use_last_error=True)
    kernel.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
    kernel.OpenEventW.restype = wt.HANDLE
    kernel.SetEvent.argtypes = [wt.HANDLE]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    event = kernel.OpenEventW(0x0002, False, _instance_name(root, scope) + '-restore')  # EVENT_MODIFY_STATE
    if not event:
        if ctypes.get_last_error() == 2:  # ERROR_FILE_NOT_FOUND
            return False
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not kernel.SetEvent(event):
            raise ctypes.WinError(ctypes.get_last_error())
        return True
    finally:
        kernel.CloseHandle(event)


def find_hud_window(title=None):
    """Find a hidden or visible WinForms HUD, excluding same-title message boxes."""
    title = HUD_TITLE if title is None else title
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, wt.LPARAM]
    user32.EnumWindows.restype = wt.BOOL
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    found = []

    @callback_type
    def visit(hwnd, _):
        # GetWindowTextW sends WM_GETTEXT to same-process windows. A dialog
        # owned by a thread waiting for this lookup cannot service that message.
        name = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, name, len(name))
        if not name.value.startswith('WindowsForms10.Window.'):
            return True
        caption = ctypes.create_unicode_buffer(len(title) + 2)
        user32.GetWindowTextW(hwnd, caption, len(caption))
        if caption.value == title:
            found.append(hwnd)
            return False
        return True

    if not user32.EnumWindows(visit, 0) and not found:
        raise ctypes.WinError(ctypes.get_last_error())
    return found[0] if found else None


def _object(path):
    try:
        value = load_json(path, encoding='utf-8-sig')
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def loopback_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def loopback_status(port, path):
    try:
        with loopback_opener().open(f'http://127.0.0.1:{port}{path}', timeout=1) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code
    except (OSError, HTTPException):
        return None


def probe_json(port, path, *, max_bytes=128 * 1024):
    opener = loopback_opener()
    try:
        with opener.open(f'http://127.0.0.1:{port}{path}', timeout=1) as response:
            data = json.loads(response.read(max_bytes).decode('utf-8-sig'))
        return data if isinstance(data, dict) else None
    except urllib.error.HTTPError as exc:
        exc.close()
        return None
    except (OSError, ValueError, HTTPException):
        return None


def probe_state(port):
    data = probe_json(port, '/hud/state')
    return data if data is not None and 'config' in data and 'metrics' in data else None


def matches_run(data, run):
    target = data.get('run') if data is not None else None
    try:
        return isinstance(target, str) and Path(target).resolve() == run.resolve()
    except (OSError, ValueError):
        return False


def run_hud_url(port, run):
    if matches_run(probe_state(port), run) and loopback_status(port, '/hud') == 200:
        return f'http://127.0.0.1:{port}/hud'
    return None


def _recording_hud_port(root):
    hud = {}
    for name in ('recording.json', 'local.recording.json'):
        overrides = _object(root / 'configs' / name).get('hud')
        if isinstance(overrides, dict):
            hud.update(overrides)
    url = hud.get('url')
    if hud.get('local_file') or not isinstance(url, str):
        return None
    try:
        address = urlsplit(url)
        if (address.scheme == 'http' and address.hostname in ('127.0.0.1', 'localhost')
                and address.path in ('', '/', '/hud', '/hud/')):
            return 80 if address.port is None else address.port
    except ValueError:
        pass
    return None


def _legacy_hud_port(arguments):
    if not isinstance(arguments, list) or not all(isinstance(argument, str) for argument in arguments):
        return None
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument('--hud-port', type=int)
    parser.add_argument('--no-hud', action='store_true')
    # Match the play CLI's HUD option prefixes without running its argument handling.
    parser.add_argument('--hud-mod', '--no-hud-mod', '--no-hud-window', action='store_true')
    try:
        parsed, _ = parser.parse_known_args(arguments)
    except (argparse.ArgumentError, SystemExit):
        return None
    if not parsed.no_hud and parsed.hud_port is not None and 1 <= parsed.hud_port <= 65535:
        return parsed.hud_port
    return None


def hud_targets(root=ROOT):
    anchor = latest_run(root) or idle_anchor(root, create=False)
    from orchestrator.conversations import selected_run
    selected = selected_run(anchor)
    recorded_port = _object(anchor / 'hud_endpoint.json').get('port')
    if type(recorded_port) is not int or not 1 <= recorded_port <= 65535:
        recorded_port = None
    ports = [recorded_port] if recorded_port else []
    state = _object(anchor / 'run_state.json')
    host = state.get('controller_host')
    arguments = _object(Path(host) / 'launch.json').get('arguments', []) if isinstance(host, str) and host else []
    if legacy_port := _legacy_hud_port(arguments):
        ports.append(legacy_port)
    if obs_port := _recording_hud_port(root):
        ports.append(obs_port)
    ports.extend(DEFAULT_PORTS)
    return selected, tuple(dict.fromkeys(ports))


def current_hud_url(root=ROOT):
    """Only use a service after verifying its actual selected run; never restart one."""
    selected, ports = hud_targets(root)
    for port in ports:
        if url := run_hud_url(port, selected):
            return url
    from .console import ensure_service
    port = ports[0]
    try:
        ensure_service(port)
    except SystemExit as exc:
        raise RuntimeError(str(exc)) from exc
    if url := run_hud_url(port, selected):
        return url
    raise RuntimeError(f'端口 {port} 的 HUD 服务显示的是其他运行，请使用 --url 显式指定 HUD 地址。')


class HudInstance:
    """The owner keeps both handles; a second opener only signals its restore queue."""
    def __init__(self, *, root=ROOT, scope=''):
        name = _instance_name(root, scope)
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.kernel.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
        self.kernel.CreateEventW.restype = wt.HANDLE
        self.kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
        self.kernel.CreateMutexW.restype = wt.HANDLE
        self.kernel.SetEvent.argtypes = [wt.HANDLE]
        self.kernel.SetEvent.restype = wt.BOOL
        self.kernel.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        self.kernel.WaitForSingleObject.restype = wt.DWORD
        self.kernel.CloseHandle.argtypes = [wt.HANDLE]
        self.event = self.mutex = None
        try:
            self.event = self.kernel.CreateEventW(None, False, False, name + '-restore')
            if not self.event:
                raise ctypes.WinError(ctypes.get_last_error())
            ctypes.set_last_error(0)
            self.mutex = self.kernel.CreateMutexW(None, False, name)
            already_exists = ctypes.get_last_error() == 183
            if not self.mutex:
                raise ctypes.WinError(ctypes.get_last_error())
            self.is_owner = not already_exists
        except Exception:
            self.close()
            raise

    def request_restore(self):
        if not self.kernel.SetEvent(self.event):
            raise ctypes.WinError(ctypes.get_last_error())

    def wake_requested(self):
        result = self.kernel.WaitForSingleObject(self.event, 0)
        if result == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        return result == 0

    def close(self):
        for name in ('mutex', 'event'):
            handle = getattr(self, name)
            if handle:
                self.kernel.CloseHandle(handle)
                setattr(self, name, None)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
