"""Provider-independent play range and optional simulator availability."""
from pathlib import Path

from .config import CHAPTER_SIDS, REPO_ROOT


def sim_available(root: Path = REPO_ROOT) -> bool:
    return (root / 'sim' / 'dist' / 'celeste-sim').is_file()


def chapter_sequence(chapter: int, scope: str) -> list[int]:
    if type(chapter) is not int or chapter not in CHAPTER_SIDS:
        raise ValueError('请选择有效的官方章节')
    if not isinstance(scope, str) or scope not in {'chapter', 'campaign', 'visited'}:
        raise ValueError('试玩范围须为单章、顺序游玩或已到访地图')
    return [chapter] if scope != 'campaign' else [i for i in sorted(CHAPTER_SIDS) if i >= chapter]


def completion_policy(scope, value=None):
    if not isinstance(scope, str) or scope not in {'chapter', 'campaign', 'visited', 'map_task'}:
        raise ValueError('未知试玩范围')
    result = value if value is not None else ('continue' if scope == 'visited' else 'stop')
    if not isinstance(result, str) or result not in {'stop', 'continue'}:
        raise ValueError('通关行为须为 stop 或 continue')
    if scope == 'map_task' and result != 'stop':
        raise ValueError('地图任务须在全部目标达成后结束试玩')
    return result
