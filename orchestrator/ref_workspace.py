"""参考工作区：把同一台电脑上其他智能体的工作区只读挂进本次容器的 /ref/<标签>，供接班的智能体直接取用前任的工具、
数据与笔记（例如 opus5.5-speedrun2 的 1A 速通工作区）。只读，写不进去；需要改动时复制到自己的 /workspace 再改。"""
from __future__ import annotations

import re
from pathlib import Path

MOUNT_ROOT = '/ref'
TAG = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')


def resolve(cfg, tags) -> list[str]:
    """核对标签：须是工作区目录（workspaces/<标签>）下已有的、不是本次自己的工作区；去重保序。"""
    chosen = []
    own = cfg.workspace_dir.resolve()
    for tag in tags or ():
        tag = str(tag).strip()
        if not TAG.fullmatch(tag):
            raise ValueError(f'参考工作区标签无效：{tag!r}')
        path = (cfg.workspace_dir.parent / tag).resolve()
        if path == own:
            raise ValueError(f'参考工作区不能是本次自己的工作区：{tag}')
        if path.parent != cfg.workspace_dir.parent.resolve() or not path.is_dir():
            raise ValueError(f'找不到参考工作区：workspaces/{tag}')
        if tag not in chosen:
            chosen.append(tag)
    return chosen


def mounts(cfg) -> list[tuple[str, Path]]:
    """[(容器里的路径, 本机目录)]，按标签顺序。"""
    return [(f'{MOUNT_ROOT}/{tag}', (cfg.workspace_dir.parent / tag).resolve())
            for tag in getattr(cfg, 'ref_workspaces', None) or ()]


def instructions(cfg) -> str:
    rows = '、'.join(f'`{target}`' for target, _ in mounts(cfg))
    return (f'{rows} 是只读挂载的其他智能体工作区（标签即目录名），里面的程序、数据、笔记与交接材料都可以直接读取和运行。'
            '它们是只读的：要改动或在原处生成文件时，先复制到自己的 /workspace 再改；其中的路径大多按对方容器里的 /workspace 写成，'
            '直接引用时注意换成 /ref 下的实际位置。')
