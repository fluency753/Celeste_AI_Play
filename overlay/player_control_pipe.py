"""The control HUD is a child of the controller and uses its private stdio."""
import json
import sqlite3
import threading

from orchestrator.control import RunControl


def serve(run_dir, requests, replies, ready=None, restored=None):
    control = RunControl(run_dir)
    for line in requests:
        try:
            request = json.loads(line)
            if request == {'ready': True} and ready is not None:
                ready.set()
                continue
            if request == {'restored': True} and restored is not None:
                restored.set()
                continue
            run, kind, text = request
            if run != str(run_dir) or not control.snapshot()['connected']:
                raise ValueError('主控尚未接管此试玩会话，指令未提交。')
            if kind in {'map_task_entry', 'map_task_append'}:
                result = {'id': control.enqueue(kind, text, connected_mode=False)}
            else:
                result = {'id': control.enqueue(kind, text)}
        except (ValueError, TypeError, OSError, sqlite3.Error) as error:
            result = {'error': str(error)}
        try:
            replies.write(json.dumps(result) + '\n')
            replies.flush()
        except OSError:
            return


class HudControlClient:
    def __init__(self, requests, replies):
        self.requests, self.replies = requests, replies
        self.lock = threading.Lock()

    def announce_ready(self):
        self._announce('ready')

    def announce_restored(self):
        self._announce('restored')

    def _announce(self, key):
        with self.lock:
            self.requests.write(json.dumps({key: True}) + '\n')
            self.requests.flush()

    def submit(self, run, kind, text):
        with self.lock:
            try:
                self.requests.write(json.dumps([run, kind, text]) + '\n')
                self.requests.flush()
                result = self.replies.readline()
                if result:
                    return json.loads(result)
            except OSError:
                pass
        return {'error': '主控的私有 HUD 连接已经关闭。'}
