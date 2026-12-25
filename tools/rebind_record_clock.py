"""Move only the recording clock of a frozen, isolated game after a capture failure."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator.game_instance import info
from orchestrator.game_process import controller_lease, idle_bridge_listener
from orchestrator.game_watch import game_dir_from
from orchestrator.lines import port_owner
from orchestrator.recording import Recorder
from orchestrator.recording_recovery import MEDIA, hold_closed_media
from orchestrator.session_store import load_json
from tools.bridge_client import BridgeClient
from tools.obs_setup import obs_processes, private_root


def rebind(game_dir: Path, run_dir: Path, bridge_port: int, save_slot: int, previous_port: int, clock_port: int) -> int:
    if not info(game_dir):
        raise ValueError('录制时钟维护要求指定 AI 专用游戏副本')
    if owner := port_owner(clock_port, bridge_port):
        raise ValueError(f'{clock_port} 是{owner}，请给录制时钟换一个别的端口')
    with controller_lease(bridge_port):     # 只看这个游戏所在的控制线，另一条线照常
        if not private_root() or obs_processes(private=True, verify=True):
            raise RuntimeError('先关闭本工作树的便携 OBS，再迁移录像时钟')
        pid = idle_bridge_listener(bridge_port)
        state = load_json(run_dir / 'run_state.json')
        if state.get('bridge_port') != bridge_port or state.get('save_slot') != save_slot:
            raise ValueError('原运行未绑定指定的桥接端口和存档槽')
        saved = Recorder.saved_session(run_dir)
        if not saved:
            raise ValueError('未找到原运行的录像会话')
        capture = Recorder.capture_directory(saved)
        files = [name for name in MEDIA if (capture / name).is_file()]
        if 'video.mkv' not in files:
            raise ValueError('无法核对旧采集的媒体写入状态')
        with hold_closed_media(capture, files):
            client = BridgeClient(port=bridge_port, timeout=30)
            try:
                hello = client.call('hello')
                if hello.get('process_id') != pid or game_dir_from(hello) != game_dir.resolve():
                    raise RuntimeError('桥接不属于指定的游戏副本，未修改录制时钟')
                reply = client.call('record', allow_reconnect=False, action='rebind_clock',
                                    save_slot=save_slot, previous_port=previous_port, clock_port=clock_port,
                                    closed_capture=str(capture))
                if reply.get('port') != clock_port:
                    raise RuntimeError('未核实录制时钟的端口')
                return reply['port']
            finally:
                client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--game-dir', required=True, type=Path)
    parser.add_argument('--run-dir', required=True, type=Path)
    parser.add_argument('--bridge-port', required=True, type=int)
    parser.add_argument('--save-slot', required=True, type=int)
    parser.add_argument('--previous-port', required=True, type=int)
    parser.add_argument('--clock-port', required=True, type=int)
    args = parser.parse_args()
    try:
        print(f'录制时钟已切至 127.0.0.1:{rebind(**vars(args))}，游戏保持冻结')
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f'{error}\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
