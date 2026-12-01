"""Portable filesystem access for the managed host's Codex file tools."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from . import codex_read as presentation


class HostFiles:
    def __init__(self, cfg, *, simulator=False):
        self.roots = {'workspace': cfg.workspace_dir.resolve(), 'kb': cfg.kb_dir.resolve()}
        if simulator:
            self.roots['sim'] = cfg.sim_dir.resolve()

    def _alias(self, path):
        root, _, relative = path.removeprefix('/').partition('/')
        if path.startswith('/') and root in self.roots:
            return self.roots[root] / relative
        target = Path(path)
        return target if target.is_absolute() else self.roots['workspace'] / target

    def normalize(self, path, name='file_path'):
        if not isinstance(path, str) or not path or '\0' in path:
            raise ValueError(f'{name} 必须是非空路径')
        target = self._alias(path).resolve()
        # Keep stable controller receipt paths for the guide and tracked KB.
        for root, directory in self.roots.items():
            if target.is_relative_to(directory):
                return (Path('/' + root) / target.relative_to(directory)).as_posix()
        return target.as_posix()

    def _load(self, path, maximum):
        with path.open('rb') as stream:
            data = stream.read(maximum + 1)
        if len(data) > maximum:
            raise ValueError(f'单文件超过 {maximum // (1024 * 1024)} MiB 读取上限')
        return data

    def read_bytes(self, path):
        target = self._alias(path)
        mode = target.stat().st_mode
        if stat.S_ISDIR(mode):
            raise IsADirectoryError(path)
        if not stat.S_ISREG(mode):
            raise ValueError('只能读取普通文件或目录')
        return self._load(target, presentation.MAX_FILE_BYTES)

    def directory(self, path, offset, limit):
        target = self._alias(path)
        names = sorted(entry.name for entry in target.iterdir())

        def format_entry(name):
            try:
                info = (target / name).lstat()
            except OSError:
                return f'{presentation._visible(name)}  （无法读取属性）'
            return presentation._format_entry(name, info)

        return presentation._directory_page(path, names, offset, limit, format_entry)

    def poppler(self, command):
        executable = shutil.which(Path(command[0]).name)
        if not executable:
            raise ValueError('本机未找到 Poppler；请通过原生文件工具读取 PDF。')
        if os.name != 'nt':
            return presentation._poppler([executable, *command[1:]])
        with tempfile.TemporaryFile() as output:
            result = subprocess.run([executable, *command[1:]], stdout=output, stderr=subprocess.DEVNULL,
                                    timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode:
                raise ValueError('本机 PDF 解析失败；请核对文件是否损坏或加密。')
            output.seek(0)
            return output.read(16 * 1024 * 1024 + 1)

    @contextmanager
    def scan(self, base, scan, *, require_directory=False):
        target = self._alias(base)
        info = target.stat()
        if stat.S_ISDIR(info.st_mode):
            yield base, self._walk(target, '', scan, 0)
        elif stat.S_ISREG(info.st_mode) and not require_directory:
            parent, _, name = base.rpartition('/')
            yield parent, [(target, None, name, info)]
        else:
            raise ValueError('path 必须是目录' if require_directory else 'path 必须是普通文件或目录')

    def _walk(self, directory, relative, scan, depth):
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            scan.skip('无法列出的目录')
            return
        for entry in entries:
            scan.entries += 1
            if scan.entries > presentation.SEARCH_ENTRIES:
                scan.limited = f'遍历 {presentation.SEARCH_ENTRIES} 个目录项'
                return
            child = f'{relative}/{entry.name}' if relative else entry.name
            try:
                info = entry.lstat()
            except OSError:
                scan.skip('无法读取属性的项')
                continue
            reparse = getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            if stat.S_ISLNK(info.st_mode) or reparse:
                scan.skip('符号链接')
            elif stat.S_ISDIR(info.st_mode):
                if depth >= presentation.MAX_DEPTH:
                    scan.skip('过深的目录')
                    continue
                yield from self._walk(entry, child, scan, depth + 1)
                if scan.limited:
                    return
            elif stat.S_ISREG(info.st_mode):
                yield entry, None, child, info
            else:
                scan.skip('特殊文件')

    def search_text(self, target, name, info, scan):
        if info.st_size > presentation.SEARCH_FILE_BYTES:
            scan.skip('超过单文件搜索上限的文件')
            return None
        if scan.bytes + info.st_size > presentation.SEARCH_TOTAL_BYTES:
            scan.limited = f'读取 {presentation.SEARCH_TOTAL_BYTES // (1024 * 1024)} MiB'
            return None
        try:
            data = self._load(target, presentation.SEARCH_FILE_BYTES)
            scan.bytes += len(data)
            return presentation._decode(data)
        except OSError:
            scan.skip('无法打开的文件')
        except ValueError:
            scan.skip('二进制、不支持编码或超限的文件')
        return None


def file_tool(cfg, operation, arguments, *, sim_root=False):
    request = {'operation': operation, 'arguments': arguments, 'sim_root': sim_root,
               'roots': {name + '_dir': str(getattr(cfg, name + '_dir')) for name in ('workspace', 'kb', 'sim')}}
    result = subprocess.run([sys.executable, '-X', 'utf8', '-m', 'orchestrator.codex_host_files'],
                            cwd=Path(__file__).resolve().parent.parent,
                            input=json.dumps(request, ensure_ascii=False), capture_output=True, timeout=95,
                            text=True, encoding='utf-8',
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    if result.returncode:
        raise ValueError('本机文件工具进程执行失败')
    return json.loads(result.stdout)


def _worker():
    request = json.load(sys.stdin)
    cfg = SimpleNamespace(**{name: Path(path) for name, path in request['roots'].items()})
    try:
        value = presentation._dispatch(request, HostFiles(cfg, simulator=request['sim_root']))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        value = {'kind': 'error', 'error': str(error)}
    print(json.dumps(value, ensure_ascii=False))


if __name__ == '__main__':
    _worker()
