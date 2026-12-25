"""本次运行的用户消息、控制指令和确认状态，SQLite 支持页面与主控跨进程交互。"""
import json
import math
import sqlite3
import time
from contextlib import contextmanager
from .efforts import valid_effort


def private_hud(directory):
    return (directory / 'private_hud_control').exists()


def control_database(directory):
    return directory / ('private_control.sqlite3' if private_hud(directory) else 'control.sqlite3')


def control_database_busy(error):
    code = getattr(error, 'sqlite_errorcode', 0)
    return code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def remaining_budget_minutes(text):
    try:
        value = float(text)
    except (TypeError, ValueError):
        value = math.nan
    if isinstance(text, bool) or not 1 <= value <= 9_999_999:
        raise ValueError('剩余现实预算须在 1–9999999 分钟之间')
    return value


class RunControl:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        # A pre-existing HUD service may still run older code. Its database
        # never carries controls or a connected heartbeat for a private Player.
        self.path = control_database(directory)
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS actions(id INTEGER PRIMARY KEY,kind TEXT,text TEXT,status TEXT,detail TEXT,wall REAL);
                CREATE TABLE IF NOT EXISTS replies(id TEXT PRIMARY KEY,text TEXT,wall REAL);
                CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY,data TEXT);
                CREATE TABLE IF NOT EXISTS preferences(key TEXT PRIMARY KEY,data TEXT);
            """)

    @contextmanager
    def _db(self, *, timeout=5, skip_busy=False):
        db = sqlite3.connect(self.path, timeout=0 if skip_busy else timeout)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        except sqlite3.OperationalError as error:
            if not skip_busy or not control_database_busy(error):
                raise
        finally:
            db.close()

    @staticmethod
    def _state(db):
        row = db.execute("SELECT data FROM state WHERE id=1").fetchone()
        return json.loads(row[0]) if row else {}

    @staticmethod
    def _connected(state):
        return not state.get("stopped") and time.time() - state.get("wall", 0) < 5

    def enqueue(self, kind, text="", *, connected_mode=None):
        if kind not in {"message", "note", "pause", "resume", "fast", "effort", "detach", "goal", "goal_clear", "stop", "cutscene_mode",
                        "interrupt", "park", "chapters", "sim_update", "act_limit", "chapter_reset", "action_permissions", "bridge_reload",
                        "detour", "playback", "map_task_entry", "map_task_append", "wall_budget"}:
            raise ValueError("未知控制指令")
        text = str(text).strip()
        if kind == 'wall_budget':
            remaining_budget_minutes(text)
            state = self.snapshot()
            if not state['connected'] or not state.get('wall_budget_control'):
                raise ValueError('当前主控暂不能调整现实预算')
        if kind == 'map_task_entry':
            data = json.loads(text)
            if (not isinstance(data, dict) or set(data) != {'id', 'approve'}
                    or not isinstance(data['id'], str) or len(data['id']) != 32 or type(data['approve']) is not bool):
                raise ValueError('地图申请决定需要原申请编号和是否批准')
        if kind == 'map_task_append':
            data = json.loads(text)
            if (not isinstance(data, dict) or set(data) != {'goal', 'expected_total'}
                    or type(data['expected_total']) is not int or not 1 <= data['expected_total'] <= 100
                    or not isinstance(data['goal'], dict)):
                raise ValueError('追加地图目标须提交一个目标及提交前的目标总数')
        if kind == 'act_limit':
            data = json.loads(text)
            if not isinstance(data, dict) or set(data) != {'frames'} or type(data['frames']) is not int:
                raise ValueError('动作帧数上限须为整数 frames')
        if kind == 'bridge_reload':
            from .bridge_reload import options
            text = json.dumps(options(json.loads(text or '{}'), fill_defaults=False), ensure_ascii=False)
        if kind == 'action_permissions':
            from .action_policy import validate_update
            validate_update(json.loads(text))
        if kind == 'chapter_reset' and text not in {'allow', 'deny'}:
            raise ValueError('章节重置策略须为 allow 或 deny')
        if kind == 'detour' and text not in {'on', 'off'}:
            raise ValueError('计划外地图许可须为 on 或 off')
        if kind == 'playback' and text not in {'on', 'off'}:
            raise ValueError('规划回放须为 on 或 off')
        if kind == 'cutscene_mode' and text not in {'auto','agent'}:
            raise ValueError('导航与剧情须为 auto 或 agent')
        if kind == "goal":
            from .goals import validate_goal
            validate_goal(json.loads(text))
        if kind == "chapters":
            # 运行中改之后要通关的范围：{"segments": [[章节, 段], ...]}（按段），或旧格式 {"queue": [章节编号, ...]}（整章）
            data = json.loads(text)
            if isinstance(data, dict) and "segments" in data:
                segments = data["segments"]
                # A 面的段是 [章节, 段号]；计划里已有的 B／C 面整章是 [章节, 0, "B"|"C"]
                if (not isinstance(segments, list) or len(segments) > 200
                        or any(not isinstance(s, list) or len(s) not in (2, 3)
                               or any(type(v) is not int or not 0 <= v <= 50 for v in s[:2])
                               or (len(s) == 3 and s[2] not in ("B", "C"))
                               for s in segments)):
                    raise ValueError("段须为 [章节编号, 段号] 或 [章节编号, 0, 面] 的列表")
            else:
                queue = data.get("queue") if isinstance(data, dict) else None
                if not isinstance(queue, list) or len(queue) > 20 or any(type(c) is not int or not 0 <= c <= 20 for c in queue):
                    raise ValueError("章节须为章节编号的列表")
        if kind == "fast" and text not in {"on", "off"}:
            raise ValueError("Fast 模式须为 on 或 off")
        if kind == 'effort' and not valid_effort(text):
            raise ValueError('推理强度须为自动或有效档位')
        if kind in {"message", "note"} and not 1 <= len(text) <= 4000:
            raise ValueError("提示须为 1–4000 个字符")
        with self._db() as db:
            if connected_mode is not None:
                # 界面校验完成后，主控可能刚退出或已经换成聊天主控。
                db.execute("BEGIN IMMEDIATE")
                state = self._state(db)
                if not self._connected(state) or bool(state.get("chat_only")) != connected_mode:
                    raise ValueError("主控连接已变化，指令尚未发送，请重试")
                if kind == 'map_task_append' and not state.get('map_task_append_control'):
                    raise ValueError('当前任务无法运行中追加地图目标，请检查任务状态及主控版本')
            cursor = db.execute("INSERT INTO actions VALUES(NULL,?,?,?,?,?)", (kind, text, "queued", "等待主控接收", time.time()))
            return cursor.lastrowid

    def apply_wall_budget(self, action_id, total_minutes, detail):
        # The game cutoff shares the caller's lock. Never wait for a SQLite writer or reader here.
        with self._db(timeout=0) as db:
            applied = db.execute("UPDATE actions SET status='submitted', detail=? WHERE id=? AND kind='wall_budget' AND status='queued'",
                                 (detail, action_id))
            if applied.rowcount != 1:
                return False
            db.execute("INSERT OR REPLACE INTO preferences VALUES('wall_budget',?)", (json.dumps(total_minutes),))
            return True

    def wall_budget_preference(self):
        with self._db() as db:
            row = db.execute("SELECT data FROM preferences WHERE key='wall_budget'").fetchone()
        if row is None:
            return None
        value = json.loads(row[0])
        if type(value) not in (int, float) or not 0 < value < math.inf:
            raise ValueError('原运行保存的预算上限无效')
        return value

    def fast_preference(self):
        with self._db() as db:
            row = db.execute("SELECT data FROM preferences WHERE key='fast'").fetchone()
            return json.loads(row[0]) if row else None

    def action_permissions_preference(self):
        from .action_policy import ActionPermissions
        with self._db() as db:
            current = db.execute("SELECT data FROM preferences WHERE key='action_permissions'").fetchone()
            if current:
                return ActionPermissions.read(json.loads(current[0])).snapshot()
            row = db.execute("SELECT data FROM preferences WHERE key='allow_chapter_reset'").fetchone()
            return ActionPermissions.legacy(json.loads(row[0])).snapshot() if row else None

    def set_action_permissions(self, data):
        from .action_policy import ActionPermissions
        value = ActionPermissions.read(data).snapshot()
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO preferences VALUES('action_permissions',?)", (json.dumps(value),))

    def detour_preference(self):
        """运行中改过的计划外地图许可（True/False）；没改过时为 None，按 run_state 与命令行决定。"""
        with self._db() as db:
            row = db.execute("SELECT data FROM preferences WHERE key='allow_detour'").fetchone()
            value = json.loads(row[0]) if row else None
            return value if type(value) is bool else None

    def set_detour(self, enabled):
        if type(enabled) is not bool:
            raise ValueError('计划外地图许可须为布尔值')
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO preferences VALUES('allow_detour',?)", (json.dumps(enabled),))

    def set_fast(self, enabled):
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO preferences VALUES('fast',?)", (json.dumps(bool(enabled)),))

    def effort_preference(self):
        with self._db() as db:
            row=db.execute("SELECT data FROM preferences WHERE key='effort'").fetchone()
            value=json.loads(row[0]) if row else None
            return value if valid_effort(value) else None

    def set_effort(self, level):
        if level is not None and not valid_effort(level):
            raise ValueError('无效的手动推理强度')
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO preferences VALUES('effort',?)",(json.dumps(level),))

    def pending(self, *, skip_busy=False):
        with self._db(skip_busy=skip_busy) as db:
            return [dict(row) for row in db.execute("SELECT * FROM actions WHERE status='queued' ORDER BY id")]
        return []

    def close_play_queue_for_chat(self, finished_wall):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._connected(self._state(db)):
                raise ValueError('该会话的主控仍在线，请直接在 HUD 中操作')
            if db.execute("INSERT OR IGNORE INTO preferences VALUES('play_queue_closed','true')").rowcount:
                db.execute("UPDATE actions SET status='error',detail=? WHERE status IN ('queued', 'waiting') AND wall<=?",
                           ('原主控已退出，未确认送达。如需继续，请重新发送。', finished_wall))

    def cutscene_preference(self):
        with self._db() as db:
            row=db.execute("SELECT data FROM preferences WHERE key='cutscene_mode'").fetchone()
            return json.loads(row[0]) if row else None

    def set_cutscene_mode(self, value):
        if value not in {'auto','agent'}:raise ValueError('导航与剧情模式无效')
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO preferences VALUES('cutscene_mode',?)",(json.dumps(value),))

    def mark(self, ident, status, detail, *, timeout=5):
        with self._db(timeout=timeout) as db:
            db.execute("UPDATE actions SET status=?,detail=? WHERE id=?", (status, detail, ident))

    def cancel_queued(self, ident, detail):
        with self._db() as db:
            db.execute("UPDATE actions SET status='error',detail=? WHERE id=? AND status='queued'", (detail, ident))

    def begin_map_append(self, ident):
        with self._db() as db:
            return db.execute("UPDATE actions SET status='working',detail=? "
                              "WHERE id=? AND kind='map_task_append' AND status='queued'",
                              ('主控正在追加地图目标', ident)).rowcount == 1

    def reply(self, ident, text):
        if text.strip():
            with self._db() as db:
                db.execute("INSERT OR REPLACE INTO replies VALUES(?,?,?)", (ident, text, time.time()))

    def heartbeat(self, *, skip_busy=False, **state):
        with self._db(skip_busy=skip_busy) as db:
            db.execute("INSERT OR REPLACE INTO state VALUES(1,?)", (json.dumps({**state, "wall": time.time()}),))
            if state.get('stopped'):
                db.execute("UPDATE actions SET status='error',detail=? WHERE kind='map_task_append' AND status='queued'",
                           ('原主控已停止，地图目标未追加',))

    def snapshot(self, *, map_append_id=None, map_action_id=None):
        with self._db() as db:
            state = self._state(db)
            actions = [dict(row) for row in db.execute("SELECT * FROM actions ORDER BY id DESC LIMIT 60")]
            # note：不打断当前操作的留言，随智能体下一次工具调用（或下一轮消息）送达，历史里与普通消息一样显示
            messages = [{**row, "id": "user:" + str(row["id"]), "role": "user"} for row in actions if row["kind"] in ("message", "note")]
            messages += [{**dict(row), "role": "assistant", "status": "submitted"} for row in
                         db.execute("SELECT * FROM replies ORDER BY wall DESC LIMIT 60")]
            messages.sort(key=lambda message: message["wall"])
            connected = self._connected(state)
            preference=db.execute("SELECT data FROM preferences WHERE key='effort'").fetchone()
            manual_effort=json.loads(preference[0]) if preference else None
            story=db.execute("SELECT data FROM preferences WHERE key='cutscene_mode'").fetchone()
            mode=json.loads(story[0]) if story else state.get('cutscene_mode','auto')
            snapshot = {**state, "cutscene_mode":mode, "effort_manual":manual_effort, "connected": connected,
                        "fast_pending":bool(connected and state.get('fast_pending')),
                        "messages": messages[-60:], "actions": actions[:10]}
            if map_action_id is not None:
                row = db.execute("SELECT id,status,detail FROM actions WHERE id=? "
                                 "AND kind IN ('map_task_entry', 'map_task_append')", (map_action_id,)).fetchone()
                snapshot['map_action_receipt'] = dict(row) if row else None
            if map_append_id is not None:
                row = db.execute("SELECT id,status,detail FROM actions WHERE id=? AND kind='map_task_append'",
                                 (map_append_id,)).fetchone()
                snapshot['map_append_receipt'] = dict(row) if row else None
            return snapshot
