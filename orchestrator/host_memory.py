"""本机内存：主控定期读取运行主控这台电脑的物理内存，写进工作区供智能体自己控制内存用量；
本机总用量超过设定的上限时，排一条不打断的提醒（随智能体下一次工具调用送达），不暂停试玩。

容器和零网络沙箱里的 /proc/meminfo 只反映 Docker 的虚拟机，看不到本机其他进程，所以由主控在本机读取。"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import time
from pathlib import Path

GB = 1024 ** 3
FILE_NAME = 'host_memory.json'
INTERVAL_S = 5.0          # 写文件的间隔
REARM_MARGIN_GB = 1.0     # 回落到上限以下这么多才重新提醒，免得在上限附近反复提醒


def read_host_memory() -> dict | None:
    """本机物理内存（字节）：total、available、used = total - available。读不到时返回 None。"""
    if sys.platform == 'win32':
        class MemoryStatus(ctypes.Structure):
            _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                        ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                        ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                        ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                        ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]
        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        total, available = int(status.ullTotalPhys), int(status.ullAvailPhys)
    else:
        try:
            fields = {}
            with open('/proc/meminfo', encoding='ascii') as stream:
                for line in stream:
                    key, _, rest = line.partition(':')
                    if key in ('MemTotal', 'MemAvailable'):
                        fields[key] = int(rest.split()[0]) * 1024
            total, available = fields['MemTotal'], fields['MemAvailable']
        except (OSError, KeyError, ValueError, IndexError):
            return None
    if total <= 0 or not 0 <= available <= total:
        return None
    return {'total': total, 'available': available, 'used': total - available}


def prompt_rule(limit_gb: float) -> str:
    return ('你的程序和这台电脑上的其他程序共用本机物理内存。容器与沙箱里的 /proc/meminfo、free 只反映 Docker 的虚拟机，'
            f'看不到本机其他进程；主控约每 {INTERVAL_S:g} 秒把本机实际内存写到 /workspace/game/host_memory.json'
            '（used_gb 是本机总用量，另有 available_gb、total_gb、limit_gb、over_limit；wall 是写入时间，Unix 秒）。'
            f'本机总用量须不超过 {limit_gb:g} GB。其他进程的用量会随时变化，开大内存或多进程的计算前先看这个文件，留出余量；'
            '进程数和每个进程的内存由你自己安排。超过上限时主控随下一次工具结果提醒一次，不暂停试玩，也不替你结束程序。')


def reminder(used_gb: float, limit_gb: float) -> str:
    return (f'（系统·内存提醒）本机内存总用量约 {used_gb:.1f} GB，超过了 {limit_gb:g} GB 的上限（含你之外的进程）。'
            '请减少自己程序的内存或进程数，并以 /workspace/game/host_memory.json 为准核对；主控不会因此暂停试玩。')


class HostMemoryMonitor:
    """按间隔把本机内存写成 JSON（原子替换）；用量从上限以下升到上限以上时提醒一次，回落足够多后重新开始监测。"""

    def __init__(self, limit_gb: float, path: Path, notify, *, interval: float = INTERVAL_S,
                 reader=None, clock=time.monotonic, wall=time.time):
        self.limit_gb = float(limit_gb)
        self.path = Path(path)
        self.notify = notify
        self.interval = interval
        self.reader, self.clock, self.wall = reader, clock, wall
        self.next_at = None
        self.alerted = False

    def tick(self) -> dict | None:
        now = self.clock()
        if self.next_at is not None and now < self.next_at:
            return None
        self.next_at = now + self.interval
        reading = (self.reader or read_host_memory)()
        if reading is None:
            return None
        used_gb = reading['used'] / GB
        over = used_gb > self.limit_gb
        record = {'total_gb': round(reading['total'] / GB, 2), 'used_gb': round(used_gb, 2),
                  'available_gb': round(reading['available'] / GB, 2), 'limit_gb': self.limit_gb,
                  'over_limit': over, 'interval_s': self.interval, 'wall': round(self.wall(), 3),
                  'scope': 'host'}
        self._write(record)
        if over and not self.alerted:
            self.alerted = True
            self.notify(reminder(used_gb, self.limit_gb))
        elif not over and used_gb <= self.limit_gb - REARM_MARGIN_GB:
            self.alerted = False
        return record

    def _write(self, record: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        pending = self.path.with_name(self.path.name + '.tmp')
        pending.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        os.replace(pending, self.path)
