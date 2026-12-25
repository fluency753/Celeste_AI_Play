"""CelesteAIBridge 的命令行测试客户端（只用标准库）。

示例：
    python tools/bridge_client.py hello
    python tools/bridge_client.py activate
    python tools/bridge_client.py observe --out shot.png
    python tools/bridge_client.py step "30,R" "1,R,J" "20,R" --stop death,room --out after.png
    python tools/bridge_client.py advance --until controllable --max 600
    python tools/bridge_client.py skip
    python tools/bridge_client.py deactivate
    python tools/bridge_client.py smoke --out-dir smoke
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import socket
import sys
import time
import traceback
from pathlib import Path

DEFAULT_PORT = 47774
# 只读、重发无副作用的指令：连接在等回复时断开（例如被别的客户端挤掉），重连后可以安全地重发
READ_ONLY = frozenset({"hello", "observe", "areas", "campaign_catalog"})
# 常驻核心 1.1.0 起：监听后把随机口令写进用户主目录下的 .celeste-ai-play（1.1.2 之前在本机应用数据目录），
# 连接的第一行要先报口令（见 IpcServer.cs）。
# 测试用这个环境变量把口令目录换到别处，不碰本机真实的口令文件。
TOKEN_DIR_ENV = "CELESTE_AI_TOKEN_DIR"
AUTH_ID = -1


class BridgeAuthError(ConnectionError):
    """常驻核心没有接受这次连接：口令不对，或需要口令而本机读不到口令文件。"""


class StepNotSent(InterruptedError):
    """A local cancellation rejected this step before its request was allocated."""


def token_dir() -> Path:
    """口令文件所在目录，与常驻核心的 IpcAuth.Folder 一致：用户主目录下的 .celeste-ai-play。
    不用 AppData：打包应用及其子进程写 AppData 会被系统重定向到应用私有的位置，另一方读不到。"""
    override = os.environ.get(TOKEN_DIR_ENV)
    return Path(override) if override else Path.home() / ".celeste-ai-play"


def token_path(port: int) -> Path:
    return token_dir() / f"ipc-{port}.token"


def read_token(port: int) -> str | None:
    """这个端口当前的连接口令；没有文件、读不了或格式不对时为 None。"""
    try:
        with open(token_path(port), "rb") as stream:
            text = stream.read(200).decode("ascii", errors="replace").strip()
    except OSError:
        return None
    return text if re.fullmatch(r"[0-9a-f]{64}", text) else None


class BridgeClient:
    """桥接只接受一个连接：新客户端连上时旧连接会被关掉（游戏照样冻结、按键绑定不变）。所以请求发不出去时
    （请求还没到桥接）重连后重发一次；只读指令在等回复时断开也重连重发。step 等会推进游戏的指令发出后才断开时
    不重发，照常报错，免得同一段按键执行两次。"""

    def __init__(self, host: str = "127.0.0.1", port: int = DEFAULT_PORT, timeout: float = 120.0):
        self.host, self.port, self.timeout = host, port, timeout
        self._connect()
        self.next_id = 1
        self.last_call_failure = None
        self.cancel_check = None
        self.step_options = None
        self.step_filter = None
        self.after_step = None
        self._cancel_sent = False
        self.reconnects = 0

    def _connect(self) -> None:
        self.sock = self.file = None
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.file = self.sock.makefile("rwb")
            self._authenticate()
            self._admission_stream_failed = False
        except BaseException as error:
            try:
                self.close()
            except OSError as close_error:
                error.add_note(f'关闭未建立的桥接连接失败：{close_error}')
            if isinstance(error, OSError):
                self._log_failure(error, 'connect')
            raise

    def _authenticate(self) -> None:
        """连接后先报口令。本机没有这个端口的口令文件时不发（旧的常驻核心没有口令；
        新核心会在第一条指令上回复需要口令，见 _call）。"""
        self.authenticated = False
        token = read_token(self.port)
        if token is None:
            return
        self.file.write((json.dumps({"id": AUTH_ID, "cmd": "auth", "token": token}) + "\n").encode("utf-8"))
        self.file.flush()
        line = self.file.readline()
        if not line:
            raise BridgeAuthError(f"桥接在核对连接口令时关闭了连接（口令文件 {token_path(self.port)}）")
        try:
            reply = json.loads(line)
        except ValueError:
            reply = None
        if isinstance(reply, dict) and reply.get("ok") is True and reply.get("auth") is True:
            self.authenticated = True
        elif isinstance(reply, dict) and reply.get("auth") == "required":
            raise BridgeAuthError(
                f"游戏里的常驻核心没有接受连接口令（口令文件 {token_path(self.port)}）。"
                "口令在游戏启动时生成：确认连的是本机正在运行的这份游戏，或重启游戏后再试")
        # 其他回复（例如 unknown cmd 'auth'）：没有口令的旧常驻核心，留着的是以前的口令文件，照常继续

    def _log_failure(self, error, phase, command=None, request_id=None):
        context = f'[bridge] {getattr(self, "host", "?")}:{getattr(self, "port", "?")} phase={phase}'
        if command is not None:
            context += f' command={command} request_id={request_id}'
        error.add_note(context)
        try:
            print(''.join(traceback.format_exception(error)), file=sys.stderr, end='', flush=True)
        except (OSError, ValueError):
            pass

    def reconnect(self) -> None:
        try:
            self.close()
        except OSError as error:
            self._log_failure(error, 'reconnect_close')
        self._connect()
        self.reconnects += 1

    def close(self) -> None:
        try:
            if self.file is not None:
                self.file.close()
        finally:
            if self.sock is not None:
                self.sock.close()

    def _send(self, data: bytes, *, command, request_id, allow_reconnect: bool = True) -> None:
        if owner_check := getattr(self, 'startup_owner_check', None):
            if command not in {'deactivate', 'cancel'}:
                owner_check()
        try:
            self.file.write(data)
            self.file.flush()
        except OSError as error:
            retry = allow_reconnect and not isinstance(error, TimeoutError)
            self._log_failure(error, 'send_before_retry' if retry else 'send', command, request_id)
            if not retry:
                raise
            self.reconnect()          # 请求没送到桥接：重连后重发一次
            self._send(data, command=command, request_id=request_id, allow_reconnect=False)

    def call(self, cmd: str, on_event=None, *, allow_reconnect: bool = True, **args) -> dict:
        serial = getattr(self, 'next_id', None)
        failure = getattr(self, 'last_call_failure', None)
        # An observe can establish the current frame, but cannot confirm that a
        # failed input path works again. Keep that evidence until a step succeeds.
        record_failure = cmd == 'step' or (cmd == 'observe' and (not failure or failure[0] != 'step'))
        try:
            reply = self._call(cmd, on_event, allow_reconnect=allow_reconnect, **args)
        except Exception as error:
            if cmd == 'map_task_admission' and isinstance(error, OSError):
                self._admission_stream_failed = True
            # A local step guard can reject the call before allocating a request ID.
            if record_failure and (cmd != 'step' or getattr(self, 'next_id', None) != serial):
                self.last_call_failure = (cmd, serial)
            raise
        if cmd in {'step', 'observe'}:
            obs = reply.get('obs')
            if not isinstance(obs, dict) or type(obs.get('frame')) is not int:
                if record_failure:
                    self.last_call_failure = (cmd, serial)
            elif cmd == 'step' or not failure or failure[0] == 'observe':
                self.last_call_failure = None
        return reply

    def _call(self, cmd: str, on_event=None, *, allow_reconnect: bool = True, **args) -> dict:
        """发送一条指令并等待它的回复。执行中桥接推送的事件（{"event": …}，例如 step 的 progress）交给 on_event。"""
        if cmd == "step" and self.cancel_check is not None and self.cancel_check():
            raise StepNotSent("推进条件已变化，本次 step 尚未发送，未执行输入")
        if cmd == 'step' and getattr(self, 'before_step', None) is not None:
            self.before_step()
        if cmd == 'step' and self.step_options is not None:
            # Session-owned constraints apply to every caller, including menu
            # helpers and retries, rather than only the public act tool.
            args.update(self.step_options())
        if cmd == 'step' and getattr(self, 'step_filter', None) is not None:
            args = self.step_filter(args)
        # socket.makefile() cannot read again after a timeout. An admission
        # retry sends the new snapshot once, never replays an earlier step.
        if (allow_reconnect and getattr(self, '_admission_stream_failed', False)
                and (cmd in READ_ONLY or cmd == 'map_task_admission')):
            self.reconnect()
        req_id = self.next_id
        self._cancel_sent = False
        if cmd == "step" and self.cancel_check is not None:
            args.setdefault("progress", 6)
        self.next_id += 1
        payload = {"id": req_id, "cmd": cmd, **args}
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._send(data, command=cmd, request_id=req_id, allow_reconnect=allow_reconnect)
        retried = False
        while True:
            try:
                line = self.file.readline()
                if not line:
                    raise ConnectionError("bridge closed the connection")
            except OSError as error:
                retry = allow_reconnect and cmd in READ_ONLY and not retried and not isinstance(error, TimeoutError)
                self._log_failure(error, 'receive_before_retry' if retry else 'receive', cmd, req_id)
                if not retry:
                    raise
                retried = True
                self.reconnect()
                self._send(data, command=cmd, request_id=req_id)
                continue
            try:
                reply = json.loads(line)
            except ValueError as error:
                self._log_failure(error, 'decode_reply', cmd, req_id)
                if cmd == 'map_task_admission':
                    raise ConnectionError(f'地图范围同步回复损坏：{error}') from error
                raise
            if cmd == 'map_task_admission' and not isinstance(reply, dict):
                raise ConnectionError('地图范围同步回复格式不正确')
            if "event" in reply:
                if on_event is not None:
                    on_event(reply)
                if self.cancel_check is not None and self.cancel_check() and not self._cancel_sent:
                    self.cancel_pending()
                continue
            if reply.get("id") == req_id:
                if not reply.get("ok") and reply.get("auth") == "required":
                    raise BridgeAuthError(
                        f"游戏里的常驻核心要求连接口令，但本机没有读到口令文件 {token_path(self.port)}。"
                        "口令由游戏启动时写入用户主目录：确认游戏与主控用同一个系统用户运行，常驻核心是 1.1.2 或更新")
                if not reply.get("ok"):
                    raise RuntimeError(f"{cmd} failed: {reply.get('error')}")
                if isinstance(reply.get('obs'), dict) and ('imageScope' in reply or 'imageError' in reply):
                    reply['obs']['screenshot'] = {'scope': reply.get('imageScope'),
                                                 'format': reply.get('imageFormat'),
                                                 'error': reply.get('imageError')}
                    if reply.get('imageMiniDialogueOnly') is True:
                        reply['obs']['screenshot']['mini_dialogue_only'] = True
                after = getattr(self, "after_step", None)
                if cmd == "step" and after is not None:
                    after(args, reply)     # 例如记下最后真正喂给游戏的那一帧按键（思考僵直时保持它）
                return reply

    def cancel_pending(self) -> None:
        """仅从 on_event 回调使用；共用当前连接，id=0 的确认由读取循环忽略。"""
        self._send(b'{"id":0,"cmd":"cancel"}\n', command='cancel', request_id=0, allow_reconnect=False)
        self._cancel_sent = True


def save_image(reply: dict, path: str | None) -> None:
    if not path:
        return
    data = reply.get("image")
    if not data:
        print(f"(no image in reply; {path} not written)")
        return
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(base64.b64decode(data))
    print(f"image -> {path}")


def summarize_obs(obs: dict) -> str:
    lines = [f"frame={obs.get('frame')} scene={obs.get('scene')} controllable={obs.get('controllable')}"]
    save = obs.get("save")
    if save:
        lines.append(f"save: {save['name']} (slot {save['slot']})")
    menu = obs.get("menu")
    if menu:
        lines.append(f"menu: current={menu.get('current')} next={menu.get('next')}")
        if "slotIndex" in menu:
            slots = ", ".join(f"{s['index']}:{s['name'] or '-'}" for s in menu.get("slots", []))
            lines.append(f"  slotIndex={menu['slotIndex']} selected={menu['slotSelected']} slots=[{slots}]")
        if "buttons" in menu:
            lines.append(f"  buttons={menu['buttons']} buttonIndex={menu['buttonIndex']}")
    level = obs.get("level")
    if level:
        lines.append(f"level: {level['sid']} side {level['side']} room {level['room']} "
                     f"cutscene={level['inCutscene']} deaths={level['deaths']}")
    p = obs.get("player")
    if p:
        lines.append(f"player: pos={p['pos']} speed={p['speed']} state={p['state']} dashes={p['dashes']} "
                     f"stamina={p['stamina']} onGround={p['onGround']}")
    if "entities" in obs:
        lines.append(f"entities in view: {len(obs['entities'])}")
    tiles = obs.get("tiles")
    if tiles:
        lines.append(f"tiles origin={tiles['origin']}")
        lines.extend("    " + row for row in tiles["rows"])
    return "\n".join(lines)


def print_step(reply: dict) -> None:
    r = reply["result"]
    print(f"stop={r['stop']} consumed={r['consumed']}/{r['planned']} loading={r['loadingFrames']} "
          f"frames {r['startFrame']}->{r['endFrame']}")
    for ev in r.get("events", []):
        print(f"  event @{ev['frame']}: {ev['type']} {ev.get('detail') or ''}")
    traj = r.get("trajectory") or []
    if traj:
        print(f"  trajectory: {len(traj)} rows, first={traj[0]}, last={traj[-1]}")
    print(summarize_obs(reply["obs"]))


def cmd_smoke(client: BridgeClient, out_dir: str) -> int:
    """接管 → 观测 → 推进 → 再观测 → 交还控制，检查帧数是否对得上。"""
    out = Path(out_dir)
    hello = client.call("hello")
    print(f"bridge {hello['bridge']} on Everest {hello['everest']}, scene={hello['scene']}")

    act = client.call("activate", entities=False, tiles=False)
    print("activated:\n" + summarize_obs(act["obs"]))
    if act["obs"].get("scene") != "Level":
        print("请先进入任意关卡（推荐 test 存档的序章）再运行 smoke。")
        client.call("deactivate")
        return 2

    before = client.call("observe")
    save_image(before, str(out / "00_before.png"))
    f0 = before["obs"]["frame"]

    time.sleep(1.0)  # 冻结期间等待 1 秒，帧号不应变化
    frozen = client.call("observe", image=False, entities=False, tiles=False)
    assert frozen["obs"]["frame"] == f0, f"frame advanced while frozen: {f0} -> {frozen['obs']['frame']}"
    print("frozen check: ok")

    one = client.call("step", inputs=["1"], image=False, entities=False, tiles=False)
    assert one["result"]["consumed"] == 1, one["result"]
    print("single-frame step: ok")

    walk = client.call("step", inputs=["30,R", "1,R,J", "20,R"], stop_on=["death", "room"])
    save_image(walk, str(out / "01_after_walk.png"))
    print_step(walk)

    client.call("deactivate")
    print("deactivated; smoke test passed")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("hello")
    sub.add_parser("activate")
    sub.add_parser("deactivate")
    sub.add_parser("skip")
    sub.add_parser("cancel")
    p_obs = sub.add_parser("observe")
    p_obs.add_argument("--out")
    p_obs.add_argument("--json", action="store_true", help="打印完整 JSON")
    p_step = sub.add_parser("step")
    p_step.add_argument("segments", nargs="+", help='如 "30,R" "1,R,J"')
    p_step.add_argument("--stop", default="", help="death,room,land,controllable,uncontrollable,refill,complete")
    p_step.add_argument("--speed", type=int, default=1, help="每个节拍推进几帧，1 为实时")
    p_step.add_argument("--out")
    p_adv = sub.add_parser("advance", help="空输入推进，直到满足条件")
    p_adv.add_argument("--until", default="controllable")
    p_adv.add_argument("--max", type=int, default=600)
    p_adv.add_argument("--speed", type=int, default=1)
    p_smoke = sub.add_parser("smoke")
    p_smoke.add_argument("--out-dir", default="smoke")
    args = ap.parse_args()

    client = BridgeClient(port=args.port)
    try:
        if args.cmd == "hello":
            print(json.dumps(client.call("hello"), ensure_ascii=False, indent=2))
        elif args.cmd == "activate":
            print(summarize_obs(client.call("activate")["obs"]))
        elif args.cmd == "deactivate":
            client.call("deactivate")
            print("deactivated")
        elif args.cmd == "skip":
            print(client.call("skip_cutscene"))
        elif args.cmd == "cancel":
            print(client.call("cancel"))
        elif args.cmd == "observe":
            reply = client.call("observe")
            save_image(reply, args.out)
            if args.json:
                reply.pop("image", None)
                print(json.dumps(reply, ensure_ascii=False, indent=2))
            else:
                print(summarize_obs(reply["obs"]))
        elif args.cmd == "step":
            stop = [s for s in args.stop.split(",") if s]
            reply = client.call("step", inputs=args.segments, stop_on=stop, speed=args.speed)
            save_image(reply, args.out)
            print_step(reply)
        elif args.cmd == "advance":
            reply = client.call("step", inputs=[f"{args.max}"], stop_on=[args.until], speed=args.speed,
                                image=False, trajectory=False)
            print_step(reply)
        elif args.cmd == "smoke":
            return cmd_smoke(client, args.out_dir)
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
