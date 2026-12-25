"""HUD 服务：提供 HUD 页面与实时数据。

- GET /hud         HUD 页面（OBS 浏览器源与置顶窗口用同一个页面）
- GET /hud/state   当前运行的统计（metrics.json）、HUD 配置与服务器时间
- GET /console     控制台：选模式、开关、模型与推理强度，启动 / 续跑 / 暂停 / 中断运行，与沙箱里的智能体对话
- /api/console/*   控制台的后端（overlay/console_api.py）；/api/console/providers 是"管理提供方"面板
                   （orchestrator/provider_settings.py：本机覆盖 configs/local.providers.json，密钥不回显）

默认显示最近一次运行（runs/latest.txt 指向的目录），每次请求都重新读取，所以 OBS 浏览器源可以一直开着，
换一局运行也不用刷新。主控运行时会在进程内自动启动它（端口被占用时说明已经有一个在跑，直接复用）。

单独启动（仓库根目录）：
    python -m overlay.server                 # http://127.0.0.1:47790/hud
    python -m overlay.server --run runs/opus/20261022-234505
"""
from __future__ import annotations

import argparse
import errno
import json
import re
import socket
import sys
import threading
import time
from contextlib import ExitStack
from functools import lru_cache
from urllib.parse import urlparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .history import read_history
from .hud_startup import HUD_PORT_IN_USE_EXIT
from .layout import Layout
from .typography import load_font
from orchestrator.control import RunControl, private_hud

REPO_ROOT = Path(__file__).resolve().parent.parent
PAGE = Path(__file__).resolve().parent / "hud.html"
CONSOLE_PAGE = Path(__file__).resolve().parent / "console.html"
CONFIG = REPO_ROOT / "configs" / "hud.json"
LOCAL_CONFIG = REPO_ROOT / "configs" / "local.hud.json"   # 本机覆盖（不入库）
DEFAULT_PORT = 47790
_wake_lock = threading.Lock()


def waking(directory):
    try:
        host = json.loads((directory / "chat_host.json").read_text(encoding="utf-8"))
        from orchestrator.conversations import login_refresh_allowance
        from orchestrator.session_store import load_json
        status = load_json(Path(host["directory"]) / "status.json")   # shared read: never blocks the host's replace
        return status.get("state") == "running" and time.time() - host["wall"] < 60 + login_refresh_allowance(directory)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def load_config() -> dict:
    config: dict = {}
    for path in (CONFIG, LOCAL_CONFIG):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for key, value in data.items():
            if isinstance(value, dict) and isinstance(config.get(key), dict):
                config[key] = {**config[key], **value}
            else:
                config[key] = value
    config["desktop_layout"] = Layout().custom
    config["font_scale"] = load_font()
    return config


def line_port(value) -> int:
    """控制台接口里的 line（桥接端口）：没给时是第一条线。"""
    return requested_line(value) or 47774


def requested_line(value) -> int | None:
    """?line=<桥接端口>（或控制请求体里的 line）：第二条控制线时返回它的桥接端口；第一条线或没给时返回 None，
    照原来跟随 runs/latest.txt（见 orchestrator/lines.py）。"""
    if value in (None, ''):
        return None
    from orchestrator.lines import DEFAULT_BRIDGE_PORT, by_bridge
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise ValueError('控制线无效') from None
    if by_bridge(port) is None:
        raise ValueError('控制线无效')
    return None if port == DEFAULT_BRIDGE_PORT else port


def anchor_run(pinned: Path | None, line: int | None = None) -> Path | None:
    if pinned is not None:
        return pinned
    if line is not None:
        from orchestrator.lines import latest_run as line_latest
        return line_latest(line)
    from orchestrator.session_store import idle_anchor, latest_run
    directory = latest_run(REPO_ROOT)
    if directory:
        from orchestrator.lines import by_bridge, run_bridge_port
        if by_bridge(run_bridge_port(directory)) is None:
            from .console_api import line_view
            directory, _, _ = line_view()
    return directory or idle_anchor(REPO_ROOT)


def current_run(pinned: Path | None, line: int | None = None) -> Path | None:
    if pinned is None and line is not None:      # 第二条控制线没有聊天会话，就是它最新的那次运行
        return anchor_run(pinned, line)
    from orchestrator.conversations import selected_run
    return selected_run(anchor_run(pinned))


@lru_cache(maxsize=8)
def _campaign_names(catalog: Path, modified_ns: int) -> dict[tuple[str, int], str]:
    data = json.loads(catalog.read_text(encoding="utf-8"))
    names = {}
    rows = data.get("maps") if isinstance(data, dict) else None
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        sid, mode = row.get("sid"), row.get("mode")
        name = row.get("name_zh") or row.get("name")
        if isinstance(sid, str) and type(mode) is int and isinstance(name, str) and name.strip():
            names[sid, mode] = name
    return names


def read_metrics(run_dir: Path | None) -> dict | None:
    if run_dir is None:
        return None
    try:
        metrics = json.loads((run_dir / "metrics.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None   # 文件正在被替换的瞬间读不到：页面保留上一帧
    if not isinstance(metrics, dict):
        return None
    sid = metrics.get("chapter")
    side = metrics.get("chapter_side", "A")
    if isinstance(sid, str) and sid and isinstance(side, str) and side in ("A", "B", "C"):
        catalog = run_dir / "campaign_catalog.json"
        try:
            names = _campaign_names(catalog, catalog.stat().st_mtime_ns)
        except (OSError, ValueError):
            return metrics
        if name := names.get((sid, ord(side) - ord("A"))):
            metrics["chapter_display_name"] = name
    return metrics


def restart_service(port: int) -> None:
    """一键更新之后换成新代码：另起一个独立的小进程等这个服务退出、再按控制台的方式重新启动它，
    然后本进程退出（控制台窗口开着时，它每 5 秒的检查也会把服务拉起来，两边谁先都行）。"""
    import os
    import subprocess
    flags = (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
             | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    root = Path(__file__).resolve().parent.parent
    try:
        subprocess.Popen([sys.executable, "-X", "utf8", "-m", "overlay.console", "--respawn-service", "--port", str(port)],
                         cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags, start_new_session=os.name != "nt")
    except OSError as exc:
        print(f"[hud] 没能启动重启助手：{exc}；控制台窗口开着时会自动重新启动服务", flush=True)

    def leave():
        time.sleep(1.0)          # 先让这次的回复发出去
        os._exit(0)
    threading.Thread(target=leave, daemon=True).start()


LOCAL_HOST = re.compile(r"(127\.0\.0\.1|localhost|\[::1\])(:\d+)?")
LOCAL_ORIGIN = re.compile(r"http://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?")
UNREAD_BODY_LIMIT = 4_000_000    # 比接受的最大请求体（知识库文件 3.5 MB）略大；更大的不读，直接关


def make_handler(pinned: Path | None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # 安静运行
            pass

        def _discard_unread_body(self) -> None:
            """回复之前把还没读的请求体读掉（有上限）。请求被拒绝时请求体往往还没读；不读就关连接，
            系统发的是复位，对方可能连这条回复都收不到（Windows 上页面只看到“连接中断”，看不到拒绝的原因）。"""
            if self.command != "POST" or getattr(self, "_body_taken", False):
                return
            self._body_taken = True
            try:
                remaining = min(int(self.headers.get("Content-Length", 0)), UNREAD_BODY_LIMIT)
                self.connection.settimeout(2)
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except (OSError, ValueError):
                pass

        def _send(self, code: int, body: bytes, ctype: str, cors: bool | str = True) -> None:
            self._discard_unread_body()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            # 跨源读取只给本机页面（127.0.0.1 / localhost 的其他端口，例如另一个 HUD 服务）；网上的页面读不到。
            # 不放行来源为 null 的页面：本地文件与任何网站里的沙箱框架都是 null，分不开。控制台的接口一律不给。
            if cors:
                origin = self.headers.get("Origin") or ""
                if LOCAL_ORIGIN.fullmatch(origin):
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
            self.send_header("Content-Length", str(len(body)))
            try:
                self.end_headers()
                self.wfile.write(body)
            except ConnectionError:
                # The polling page was closed or navigated away during the response.
                self.close_connection = True

        def _local_request(self) -> bool:
            """请求头的 Host 必须是本机名字。网页把自己的域名解析到 127.0.0.1 再来访问时，
            Host 仍是它的域名，据此拒绝；不带 Host 的不是浏览器，放行。"""
            host = (self.headers.get("Host") or "").strip().lower()
            if not host or LOCAL_HOST.fullmatch(host):
                return True
            self._send(403, "只接受用本机地址（127.0.0.1 或 localhost）访问".encode("utf-8"),
                       "text/plain; charset=utf-8", cors=False)
            return False

        def do_GET(self):
            if not self._local_request():
                return
            path = self.path.split("?", 1)[0]
            if path in ("/", "/hud", "/hud/"):
                self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif path in ("/map_task_controls.js", "/console/map_task_controls.js", "/hud/map_task_controls.js"):
                self._send(200, PAGE.with_name("map_task_controls.js").read_bytes(), "text/javascript; charset=utf-8", cors=False)
            elif path in ("/console", "/console/"):
                self._send(200, CONSOLE_PAGE.read_bytes(), "text/html; charset=utf-8")
            elif path.startswith("/api/console/"):
                from urllib.parse import parse_qs
                from . import console_api
                query = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                try:
                    handler = {"/api/console/status": lambda: console_api.status(line_port(query.get("line"))),
                               "/api/console/options": lambda: console_api.options(line_port(query.get("line"))),
                               "/api/console/runs": console_api.runs, "/api/console/about": console_api.about,
                               "/api/console/prefs": console_api.load_prefs,
                               "/api/console/providers": console_api.providers_list,
                               "/api/console/profiles": console_api.profiles_payload,
                               "/api/console/update": lambda: console_api.update_check(channel=query.get("channel", "dev")),
                               "/api/console/versions": console_api.versions,
                               "/api/console/kb": lambda: console_api.kb_list(query.get("mode", "speedrun")),
                               "/api/console/kb/file": lambda: console_api.kb_read(query.get("mode", "speedrun"),
                                                                                   query.get("path", "")),
                               "/api/console/personal-prompt": lambda: console_api.personal_prompt_read(query.get("scope", "all")),
                               "/api/console/stop-confirmation": console_api.stop_confirmation_read,
                               "/api/console/stop-categories": console_api.stop_categories_read,
                               "/api/console/prompt/file": lambda: console_api.prompt_read(query.get("name", ""))}.get(path)
                    if handler is None:
                        self._send(404, b"not found", "text/plain", cors=False)
                        return
                    self._json(200, handler(), cors=False)
                except ValueError as exc:
                    self._json(400, {"error": str(exc)}, cors=False)
                except Exception as exc:  # noqa: BLE001（控制台的查询出错时把原因交给页面）
                    self._json(500, {"error": str(exc)}, cors=False)
            elif path == '/api/saves':
                from orchestrator.saves import inventory, supports_unicode
                try:
                    self._send(200, json.dumps({'saves': inventory(), 'unicode_names': supports_unicode()}, ensure_ascii=False).encode('utf-8'), 'application/json')
                except ValueError as exc:
                    self._send(503, json.dumps({'saves': [], 'error': str(exc)}, ensure_ascii=False).encode('utf-8'), 'application/json')
            elif path == '/api/models':
                from orchestrator.runtimes import runtime
                try:
                    from urllib.parse import parse_qs
                    query = parse_qs(urlparse(self.path).query)
                    refresh = query.get('refresh') == ['1']
                    payload = runtime(query.get('engine',['codex'])[0]).models(query.get('provider',[None])[0], refresh=refresh)
                    self._send(200, json.dumps(payload, ensure_ascii=False).encode('utf-8'), 'application/json')
                except (RuntimeError, OSError, ValueError, TimeoutError) as exc:
                    self._send(503, json.dumps({'models': [], 'error': '无法读取模型列表：' + str(exc)}, ensure_ascii=False).encode('utf-8'), 'application/json')
            elif path == "/api/control/map-catalog":
                try:
                    directory = current_run(pinned, self._query_line())
                    if directory is None:
                        raise ValueError('当前没有地图任务')
                    from orchestrator.session_store import load_json
                    catalog = load_json(directory / 'campaign_catalog.json')
                    self._json(200, {'run': str(directory), 'maps': catalog['maps']}, cors=False)
                except (OSError, ValueError, KeyError) as exc:
                    self._json(400, {'error': '无法读取本次地图目录：' + str(exc)}, cors=False)
            elif path == "/api/control":
                try:
                    line = self._query_line()
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                from urllib.parse import parse_qs
                query = parse_qs(urlparse(self.path).query)
                append_id = query.get('map_append_id', [None])[0]
                action_id = query.get('map_action_id', [None])[0]
                directory = current_run(pinned, line)
                anchor = anchor_run(pinned, line)
                metrics = read_metrics(directory) or {}
                payload = {"run": str(directory), "model": metrics.get("model"), "room": metrics.get("room"),
                           "control": (RunControl(directory).snapshot(map_append_id=append_id, map_action_id=action_id)
                                       if directory else {"connected": False})}
                if directory:
                    state = payload['control']
                    state['private_hud_control'] = private_hud(directory) and not (state.get('stopped') or state.get('chat_only'))
                if pinned is None and line is None and not payload['control'].get('connected'):
                    from .console_api import latest_run, player_ownership_refusal
                    if reason := player_ownership_refusal(latest_run()).get('reason'):
                        payload['control']['ownership_error'] = reason
                from orchestrator.chat import can_wake
                from orchestrator.conversations import catalog, read_json, session_key
                selected = read_json(directory / "run_state.json") if directory else {}
                payload["line"] = line
                payload["can_wake"] = can_wake(directory, state=selected) if line is None else False
                payload["waking"] = waking(directory) if directory and not payload["control"]["connected"] else False
                payload["sessions"] = ([{"id":record["key"], "label":record["label"], "model":record["model"]}
                                        for record in catalog(anchor)] if line is None or pinned is not None else [])
                from orchestrator.launch_options import recording_options
                payload['recording_options'] = recording_options(selected, legacy=bool(selected) and selected.get('session_kind') != 'ready')
                payload["selected_session"] = session_key(selected) if selected.get("session_id") else None
                from orchestrator.runtimes import configured_runtimes
                payload["runtimes"] = configured_runtimes()
                payload["runtime"] = selected.get("engine", "codex") + ":" + selected.get("provider", "codex" if selected.get("engine", "codex") == "codex" else "anthropic")
                payload['save'] = selected.get('save')
                payload['save_slot'] = selected.get('save_slot')
                from orchestrator.session_actions import operation_status
                payload["operation"] = operation_status(anchor)
                payload["ready_to_play"] = selected.get('session_kind') == 'ready'
                payload['session_management'] = pinned is None and line is None
                idle = selected.get('session_kind') in {'idle', 'standby'}
                payload['can_create_session']=payload['can_wake'] or idle
                from orchestrator.play_scope import sim_available
                payload['sim_available']=sim_available(REPO_ROOT)
                self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json")
            elif path == "/hud/state":
                try:
                    run_dir = current_run(pinned, self._query_line())
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                metrics = read_metrics(run_dir)
                config = load_config()
                payload = {"now": time.time(), "config": config, "metrics": metrics,
                           "run": str(run_dir) if run_dir else None, "session_management": pinned is None}
                self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                           "application/json; charset=utf-8")
            elif path == "/hud/history":
                try:
                    run_dir = current_run(pinned, self._query_line())
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                from urllib.parse import parse_qs
                query = parse_qs(urlparse(self.path).query)
                limit = int(query["limit"][0]) if query.get("limit", [""])[0].isdigit() else 12
                payload = {"run": str(run_dir) if run_dir else None,
                           "items": read_history(run_dir, read_metrics(run_dir), limit)}
                self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
            elif path == '/hud/tools':
                from .tool_history import read_tools
                try:
                    run_dir = current_run(pinned, self._query_line())
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                payload = {'run': str(run_dir) if run_dir else None, **read_tools(run_dir)}
                # 工具调用记录含智能体的命令与路径：只给本机页面
                self._send(200, json.dumps(payload, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8',
                           cors="local")
            else:
                self._send(404, b"not found", "text/plain")

        def _query_line(self) -> int | None:
            from urllib.parse import parse_qs
            return requested_line(parse_qs(urlparse(self.path).query).get('line', [None])[0])

        def _json(self, code: int, payload, cors: bool = True) -> None:
            self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8",
                       cors=cors)

        def _body(self, limit: int = 20000) -> dict:
            """控制请求：只接受本机页面发来的 JSON 对象。"""
            origin = self.headers.get("Origin")
            if origin and (urlparse(origin).scheme != "http" or urlparse(origin).hostname not in {"127.0.0.1", "localhost"}):
                raise ValueError("只接受本机控制页面")
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                raise ValueError("请求必须是 JSON")
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= limit:
                raise ValueError("请求大小无效")
            self._body_taken = True
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("请求必须是 JSON 对象")
            return data

        def do_POST(self):
            if not self._local_request():
                return
            if self.path.startswith("/api/console/"):
                from . import console_api
                try:
                    data = self._body(3_500_000 if self.path == "/api/console/kb/file"
                                      else 700_000 if self.path in {"/api/console/prompt/file", "/api/console/personal-prompt",
                                                                    "/api/console/profiles/create", "/api/console/profiles/save"}
                                      else 60000)
                    if pinned is not None:
                        raise ValueError("固定预览模式的 HUD 服务不提供控制台操作")
                    if self.path == "/api/console/client-error":
                        # 控制台页面的脚本错误：只写本机日志，不占用控制台操作的锁
                        self._json(200, console_api.client_error(data), cors=False)
                        return
                    if self.path == "/api/console/providers/test":
                        # 连通测试只读配置、最多等 20 秒：不占用控制台操作的锁，免得其他操作跟着等
                        self._json(200, console_api.providers_test(data), cors=False)
                        return
                    with _wake_lock:
                        if self.path == "/api/console/start":
                            result = console_api.start(data.get("options"), bridge_port=line_port(data.get("line")),
                                                       save_game_dir=data.get("save_game_dir"))
                        elif self.path == "/api/console/preview":
                            result = console_api.preview(data.get("options"), bridge_port=line_port(data.get("line")),
                                                         save_game_dir=data.get("save_game_dir"))
                        elif self.path == "/api/console/campaign-catalog":
                            result = console_api.campaign_catalog(data.get("bridge_port", 47774), data.get("mcp_port", 47780))
                        elif self.path == "/api/console/resume":
                            result = console_api.resume(str(data.get("run", "")), bool(data.get("fresh_session")),
                                                       bool(data.get("new_recording")))
                        elif self.path == "/api/console/release":
                            result = console_api.release(line_port(data.get("line")), expected_target=data.get("target"))
                        elif self.path == "/api/console/instance/create":
                            result = console_api.instance_create(data)
                        elif self.path == "/api/console/instance/launch":
                            result = console_api.instance_launch(line_port(data.get("line")))
                        elif self.path == "/api/console/lines/assign":
                            result = console_api.line_assign(data)
                        elif self.path == "/api/console/prefs":
                            result = console_api.save_prefs(data)
                        elif self.path == "/api/console/last":
                            # 与本机设置、游戏位置写同一个文件（configs/local.console.json）：同样在操作锁里写
                            result = console_api.save_last(data.get("values"))
                        elif self.path == "/api/console/machine":
                            result = console_api.save_machine(data.get("settings"))
                        elif self.path == "/api/console/provider-usage":
                            result = console_api.save_provider_usage(data)
                        elif self.path == "/api/console/prompt/preview":
                            result = console_api.prompt_preview(data.get("options"), data.get("engine"))
                        elif self.path == "/api/console/personal-prompt":
                            result = console_api.personal_prompt_write(data.get("scope"), data.get("text"), data.get("version"))
                        elif self.path == "/api/console/stop-confirmation":
                            result = console_api.stop_confirmation_write(data.get("text"), data.get("version"))
                        elif self.path == "/api/console/stop-categories":
                            result = console_api.stop_categories_write(data)
                        elif self.path == "/api/console/prompt/file":
                            result = console_api.prompt_write(str(data.get("name", "")), data.get("text"), data.get("version"))
                        elif self.path == "/api/console/prompt/reset":
                            result = console_api.prompt_reset(str(data.get("name", "")))
                        elif self.path == "/api/console/kb/file":
                            result = console_api.kb_write(str(data.get("mode", "")), str(data.get("path", "")),
                                                          data.get("text"), data.get("mtime"))
                        elif self.path == "/api/console/kb/reset":
                            result = console_api.kb_reset(str(data.get("mode", "")), str(data.get("path", "")))
                        elif self.path == "/api/console/profiles/select":
                            result = console_api.profile_select(data.get("id"))
                        elif self.path == "/api/console/profiles/create":
                            result = console_api.profile_create(data)
                        elif self.path == "/api/console/profiles/save":
                            result = console_api.profile_save(data)
                        elif self.path == "/api/console/profiles/rename":
                            result = console_api.profile_rename(data)
                        elif self.path == "/api/console/profiles/delete":
                            result = console_api.profile_delete(data)
                        elif self.path == "/api/console/update":
                            result = console_api.update_apply(data.get("channel", "dev"))
                        elif self.path == "/api/console/rollback":
                            result = console_api.rollback(data)
                        elif self.path == "/api/console/providers":
                            result = console_api.providers_save(data)
                        elif self.path == "/api/console/providers/remove":
                            result = console_api.providers_remove(data)
                        else:
                            raise ValueError("未知控制台接口")
                    self._json(200, result, cors=False)
                    if self.path in ("/api/console/update", "/api/console/rollback") and result.get("restart"):
                        restart_service(self.server.server_address[1])
                except (ValueError, TypeError, RuntimeError, OSError, KeyError) as exc:
                    self._json(400, {"error": str(exc)}, cors=False)
                return
            try:
                if self.path != "/api/control":
                    raise ValueError("未知控制接口")
                data = self._body()
                line = requested_line(data.get("line")) if pinned is None else None
                directory = current_run(pinned, line)
                if directory is None or data.get("run") != str(directory):
                    raise ValueError("当前运行已变化，请刷新后重试")
                control = RunControl(directory)
                if (data.get('kind') not in {'switch', 'new_session'}
                        and private_hud(directory)):
                    state = control.snapshot()
                    if not (state.get('stopped') or state.get('chat_only')):
                        raise ValueError('本次试玩的控制只接受主控打开的专用 HUD 窗口。')
                from orchestrator.session_actions import operation_status, BUSY
                if line is not None and data.get('kind') in {'new_session', 'disconnect', 'play_session', 'switch', 'wake'}:
                    raise ValueError('第二条控制线不提供会话管理与结束后的聊天')
                if operation_status(anchor_run(pinned, line)).get('status') in BUSY:
                    raise ValueError('会话正在准备或接入，请等待完成')
                if data.get('kind') in {'new_session', 'disconnect', 'play_session'}:
                    if pinned is not None:
                        raise ValueError('固定预览模式不提供会话管理，请使用跟随最新运行的 HUD 服务')
                    from orchestrator.session_actions import create_session, disconnect, play_session
                    with _wake_lock:
                        if current_run(pinned) != directory:
                            raise ValueError('当前会话已变化，请重试')
                        if data['kind'] == 'disconnect':
                            disconnect(anchor_run(pinned), directory)
                            result = {'disconnected': True}
                        else:
                            options = json.loads(data.get('text') or '{}')
                            result = (create_session if data['kind'] == 'new_session' else play_session)(anchor_run(pinned), directory, options)
                    self._send(200, json.dumps(result, ensure_ascii=False).encode('utf-8'), 'application/json')
                    return
                if data.get("kind") == "switch":
                    from orchestrator.conversations import switch_session
                    with _wake_lock:
                        # 重新核对，避免两个客户端同时切换到不同会话。
                        if current_run(pinned) != directory:
                            raise ValueError("当前会话已变化，请重试")
                        target = switch_session(anchor_run(pinned), directory, data.get("text"))
                    self._send(200, json.dumps({"run": str(target)}).encode(), "application/json")
                    return
                if data.get("kind") == "wake":
                    from orchestrator.chat import can_wake
                    from orchestrator.background import launch
                    with _wake_lock:
                        if not can_wake(directory):
                            raise ValueError("当前运行尚未进入可唤起聊天的状态")
                        if not control.snapshot()["connected"] and not waking(directory):
                            host, status = launch(["--run", str(directory)], service="chat")
                            (directory / "chat_host.json").write_text(json.dumps({
                                "directory": str(host), "wall": time.time()}), encoding="utf-8")
                    self._send(200, b'{"waking":true}', "application/json")
                    return
                connection = control.snapshot()
                if not connection["connected"]:
                    raise ValueError("主控未连接，消息尚未发送")
                connected_mode = data.get('chat_only', bool(connection.get('chat_only')))
                if type(connected_mode) is not bool:
                    raise ValueError('主控连接模式须为布尔值')
                if data.get('kind') == 'effort':
                    if not control.snapshot().get('effort_control'):
                        raise ValueError('当前主控还不支持手动推理强度，请更新主控后重试')
                if data.get('kind') in {'chapter_reset', 'action_permissions'} and not control.snapshot().get('chapter_reset_control'):
                    raise ValueError('当前主控不支持实时章节重置策略')
                if data.get('kind') == 'action_permissions' and control.snapshot().get('action_policy_supported') is not True:
                    raise ValueError('当前会话未加载新版操作策略，不能独立修改三项权限')
                if data.get('kind') == 'detour' and not control.snapshot().get('detour_control'):
                    raise ValueError('当前主控不支持实时修改计划外地图许可（需要单章或顺序范围的试玩与新版操作策略）')
                if data.get('kind')=='cutscene_mode' and not control.snapshot().get('cutscene_control'):
                    raise ValueError('请断开并重新连接会话后再切换导航与剧情模式')
                if data.get('kind') == 'sim_update' and not control.snapshot().get('sim_control'):
                    raise ValueError('当前主控尚未提供在线推演设置，请先使用支持此功能的主控')
                if data.get('kind') == 'act_limit' and not control.snapshot().get('act_limit_control'):
                    raise ValueError('当前主控尚未提供在线动作帧数设置，请先使用支持此功能的主控')
                if data.get('kind') == 'note' and not control.snapshot().get('note_control'):
                    raise ValueError('当前主控还不支持不打断的留言，请更新主控后重新接入，或改发普通消息')
                if data.get('kind') == 'playback' and not control.snapshot().get('playback_control'):
                    raise ValueError('当前主控尚未提供在线规划回放开关')
                if data.get('kind') == 'bridge_reload' and not control.snapshot().get('bridge_reload_control'):
                    raise ValueError('当前主控或桥接尚未支持不停录重载；需要先安装常驻核心并重新接入')
                if data.get('kind') == 'park' and not control.snapshot().get('park_control'):
                    raise ValueError('请先暂停使用独立存档槽的试玩，等当前轮次结束再挂起')
                if data.get("kind") in {"goal", "goal_clear", "stop"} and not control.snapshot().get("goals_enabled"):
                    raise ValueError("当前未在试玩，不能修改或触发停止目标")
                if data.get("kind") == "map_task_entry" and not (control.snapshot().get("chapter_plan") or {}).get("map_task"):
                    raise ValueError("当前没有进行中的地图任务")
                if data.get("kind") == "chapters" and not control.snapshot().get("chapters_control"):
                    raise ValueError("这次运行不能在运行中改章节（已经结束，或主控版本较旧）")
                ident = control.enqueue(data.get("kind"), data.get("text", ""),
                                        connected_mode=connected_mode)
                self._send(200, json.dumps({"id": ident}).encode(), "application/json")
            except (ValueError, TypeError, RuntimeError, OSError) as exc:
                self._send(400, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json")

    return Handler


# Fetch §2.9 (https://fetch.spec.whatwg.org/#port-blocking), 非特权端口。
# Windows 的动态端口范围可从 1024 开始，系统分配成功不代表 WebView2 能访问。
_BLOCKED_HUD_PORTS = {1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000,
                      6566, 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080}


class HudServer(ThreadingHTTPServer):
    """Windows 上 SO_REUSEADDR 允许第二个进程绑定同一个端口（两个 HUD 服务同时监听，请求随机落到旧版本上），
    所以在 Windows 上不设它：端口被占用时绑定失败，调用方据此沿用已有的服务。"""
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True

    def server_bind(self):
        requested = self.server_address
        if requested[1] != 0:
            return super().server_bind()
        # 只为动态端口筛选。保留不合适的绑定，避免系统再分配同一端口。
        # 最终选中的套接字直接用于监听，中间没有释放再抢占的窗口。
        with ExitStack() as rejected:
            while True:
                super().server_bind()
                if self.server_port >= 1024 and self.server_port not in _BLOCKED_HUD_PORTS:
                    return
                rejected.enter_context(self.socket)
                self.socket = socket.socket(self.address_family, self.socket_type)
                self.server_address = requested


def start_in_thread(port: int = DEFAULT_PORT, pinned: Path | None = None) -> ThreadingHTTPServer | None:
    """在后台线程启动 HUD 服务；端口已被占用（已有 HUD 服务在跑）时返回 None。"""
    try:
        server = HudServer(("127.0.0.1", port), make_handler(pinned))
    except OSError:
        return None
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="hud-server", daemon=True).start()
    return server


def _port_in_use(error: OSError, port: int) -> bool:
    winerror = getattr(error, "winerror", None)
    if error.errno == errno.EADDRINUSE or winerror == 10048:
        return True
    if winerror != 10013:
        return False
    # On Windows an exclusive listener can make a second bind return access denied.
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--run", help="固定显示某一次运行的目录（默认跟随 runs/latest.txt）")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    pinned = Path(args.run).resolve() if args.run else None
    try:
        server = HudServer(("127.0.0.1", args.port), make_handler(pinned))
    except OSError as exc:
        print(f"HUD 无法监听 127.0.0.1:{args.port}：{exc}", file=sys.stderr, flush=True)
        return HUD_PORT_IN_USE_EXIT if _port_in_use(exc, args.port) else 1
    print(f"HUD：http://127.0.0.1:{server.server_port}/hud（Ctrl+C 结束）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
