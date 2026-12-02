"""离线房间库：在 test 存档里逐个载入官方地图的房间（桥接 load_room，Madeline 在房间的出生点），把刚载入、可以操作时的
完整观测（与试玩时工作区 game/rooms/ 的首次观测同一格式）和模拟器起始状态（sim_state，可以直接给 /sim 的 --state）
写进输出目录。智能体没进过的房间也能离线建房间模型、直接用 /sim 从出生点推演。

前提：游戏开着、没有主控占用桥接，test 存档停在任意一个关卡里（Madeline 在关卡场景中）。不调用模型，不录像；
用完后断开桥接（游戏恢复正常运行，test 存档停在最后载入的房间）。

用法（仓库根目录）：
    python tools/export_room_library.py --chapters 1A,1B,2C --out local/room_library
    python tools/export_room_library.py --chapters all --out local/room_library --port 47775
    python tools/export_room_library.py --chapters 3A --rooms 00-a,01-b --out local/room_library --force

输出：<out>/<SID 里的 / 换成 _>_<面>/<房间>.obs.json（{"obs": 观测, "snapshot": {...}}）、<房间>.sim.json（起始状态），
以及同目录的 index.json（每个房间：是否导出、等了几帧、可否操作、出生点、说明）。已有的文件跳过（--force 重导）。
房间列表取自本机模拟器的整章地图（sim/dist 与 sim/maps，见 orchestrator/chapter_map.py）。
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from orchestrator import chapter_map  # noqa: E402
from orchestrator.config import CHAPTER_SIDS, SIDE_CHAPTERS, SIDES  # noqa: E402
from orchestrator.observation import enrich_obs  # noqa: E402
from tools.bridge_client import DEFAULT_PORT, BridgeClient  # noqa: E402

QUIET = dict(trajectory=False, image=False, entities=False, tiles=False)
WAIT_FRAMES = 900


def parse_chapters(text: str) -> list[tuple[int, str]]:
    """"1A,1B,9C" 或 all → [(章节编号, 面)]；章节编号同 --chapters（0 序章……9 核心 = 8 章、10 告别）。"""
    if text.strip().lower() == 'all':
        return [(cid, side) for cid in CHAPTER_SIDS for side in SIDES if side == 'A' or cid in SIDE_CHAPTERS]
    chosen = []
    for token in (t.strip().upper() for t in text.split(',') if t.strip()):
        side = token[-1] if token[-1] in SIDES else 'A'
        number = token[:-1] if token[-1] in SIDES else token
        if not number.isdigit() or int(number) not in CHAPTER_SIDS:
            raise ValueError(f'章节写法无效：{token}（例如 1A、2B、10）')
        cid = int(number)
        if side != 'A' and cid not in SIDE_CHAPTERS:
            raise ValueError(f'{token}：这一章没有 {side} 面')
        if (cid, side) not in chosen:
            chosen.append((cid, side))
    return chosen


def room_list(sid: str, side: str) -> list[dict]:
    cfg = SimpleNamespace(sim_dir=REPO_ROOT / 'sim' / 'dist')
    with tempfile.TemporaryDirectory() as folder:
        path, error = chapter_map.export(cfg, Path(folder), sid, side)
        if path is None:
            raise RuntimeError(error)
        return json.loads(path.read_text(encoding='utf-8'))['rooms']


def write_json(path: Path, data) -> None:
    pending = path.with_name(path.name + '.tmp')
    pending.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    pending.replace(path)


def load_room(c: BridgeClient, chapter: int, side: str, room: str, speed: int) -> tuple[dict, int]:
    """载入房间，等到新房间里可以操作（或者到等待上限）；返回 (最后的简要观测, 等了几帧)。"""
    obs = c.call('observe', image=False, entities=False, tiles=False)['obs']
    waited = 0
    while obs.get('scene') != 'Level' and waited < WAIT_FRAMES:     # 上一个房间还在载入
        obs = c.call('step', inputs=['10'], speed=speed, **QUIET)['obs']
        waited += 10
    c.call('load_room', room=room, chapter=chapter, mode=SIDES.index(side))
    obs = c.call('step', inputs=['1'], speed=speed, **QUIET)['obs']
    waited = 1
    while waited < WAIT_FRAMES and not (obs.get('scene') == 'Level' and obs.get('controllable')
                                        and (obs.get('level') or {}).get('room') == room):
        obs = c.call('step', inputs=['10'], speed=speed, **QUIET)['obs']
        waited += 10
    return obs, waited


def export_room(c: BridgeClient, folder: Path, chapter: int, side: str, room: dict, speed: int, force: bool) -> dict:
    name = room['name']
    obs_path, sim_path = folder / f'{name}.obs.json', folder / f'{name}.sim.json'
    if obs_path.is_file() and sim_path.is_file() and not force:
        return {'room': name, 'exported': True, 'skipped': True}
    brief, waited = load_room(c, chapter, side, name, speed)
    level = brief.get('level') or {}
    row = {'room': name, 'waited': waited, 'controllable': bool(brief.get('controllable')), 'scene': brief.get('scene'),
           'loaded_room': level.get('room')}
    if brief.get('scene') != 'Level' or level.get('room') != name:
        row.update(exported=False, note='载入后没有停在这个房间（可能是剧情、过场或不能单独载入的房间）')
        return row
    reply = c.call('observe', image=False, scope='room', fields=True)
    obs = enrich_obs(reply['obs'])
    state = c.call('sim_state', margin=4)['state']
    player = obs.get('player') or {}
    row['spawn'] = [player.get('x'), player.get('y')] if player else None
    write_json(obs_path, {'decision': 0, 'obs': obs,
                          'snapshot': {'historical': True, 'kind': 'room_library', 'frame': obs.get('frame'),
                                       'loaded_by': 'load_room', 'waited_frames': waited,
                                       'controllable': row['controllable']}})
    write_json(sim_path, state)
    if not row['controllable']:
        row['note'] = f'等了 {waited} 帧仍不可操作（照样导出当时的观测与状态）'
    row['exported'] = True
    return row


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--chapters', required=True, help='逗号分隔的章节与面，例如 1A,1B,9C；all 为全部官方章节的各面')
    ap.add_argument('--rooms', help='只导出这些房间（逗号分隔；只用于单个章节面）')
    ap.add_argument('--out', required=True, type=Path, help='输出目录（不入库，例如 local/room_library）')
    ap.add_argument('--port', type=int, default=DEFAULT_PORT, help='桥接端口（AI 副本用它自己的端口）')
    ap.add_argument('--speed', type=int, default=60, help='载入等待时的倍速（只跳过绘制，逻辑逐帧照常）')
    ap.add_argument('--force', action='store_true', help='已有的文件也重新导出')
    args = ap.parse_args()
    targets = parse_chapters(args.chapters)
    only = [r.strip() for r in (args.rooms or '').split(',') if r.strip()]
    if only and len(targets) != 1:
        ap.error('--rooms 只能和单个章节面一起用')
    c = BridgeClient(port=args.port)
    obs = c.call('activate', entities=False, tiles=False)['obs']
    try:
        if (obs.get('save') or {}).get('name') != 'test':
            print('需要 test 存档（load_room 只在 test 存档里可用）', file=sys.stderr)
            return 2
        if obs.get('scene') != 'Level':
            print('test 存档要先停在某个关卡里（load_room 需要关卡场景）', file=sys.stderr)
            return 2
        failures = 0
        for chapter, side in targets:
            sid = CHAPTER_SIDS[chapter]
            folder = args.out / f"{sid.replace('/', '_')}_{side}"
            folder.mkdir(parents=True, exist_ok=True)
            rooms = room_list(sid, side)
            if only:
                missing = sorted(set(only) - {r['name'] for r in rooms})
                if missing:
                    ap.error(f'{sid} {side} 面没有这些房间：{", ".join(missing)}')
                rooms = [r for r in rooms if r['name'] in only]
            index_path = folder / 'index.json'
            index = json.loads(index_path.read_text(encoding='utf-8')) if index_path.is_file() else {}
            for room in rooms:
                try:
                    row = export_room(c, folder, chapter, side, room, args.speed, args.force)
                except (RuntimeError, OSError, KeyError, ValueError) as error:
                    row = {'room': room['name'], 'exported': False, 'note': f'{type(error).__name__}: {error}'}
                if not row.pop('skipped', False):
                    index[room['name']] = row
                    write_json(index_path, index)
                failures += not row.get('exported')
                print(f"{sid} {side} {room['name']}: {'ok' if row.get('exported') else row.get('note')}", flush=True)
        print(f'完成；未导出 {failures} 个房间 → {args.out}')
        return 0 if failures == 0 else 1
    finally:
        try:
            c.call('deactivate')
        finally:
            c.close()


if __name__ == '__main__':
    sys.exit(main())
