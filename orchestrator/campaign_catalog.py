"""Read the loaded map identities from the bridge's existing connection."""

from contextlib import nullcontext
import sys

FORMAT = 1


def read_idle_catalog(port, *, timeout):
    """Hold the same Windows lease as the controller through the whole connection."""
    from .game_process import controller_lease, idle_bridge_listener
    from tools.bridge_client import BridgeClient

    with controller_lease(port) if sys.platform == 'win32' else nullcontext():
        if sys.platform == 'win32':
            idle_bridge_listener(port)
        client = BridgeClient(port=port, timeout=timeout)
        try:
            return read_catalog(client)
        finally:
            client.close()


def read_catalog(client):
    """Request a fresh catalogue. The caller owns the bridge connection."""
    hello = client.call("hello")
    if hello.get("campaign_catalog") != FORMAT:
        raise ValueError("游戏桥接不支持读取已加载地图目录，请更新 Bridge")
    reply = client.call("campaign_catalog")
    maps = reply.get("maps")
    if reply.get("catalog_version") != FORMAT or not isinstance(maps, list) or not maps:
        raise ValueError("游戏未返回可用的地图目录")
    identities = set()
    for row in maps:
        if not isinstance(row, dict):
            raise ValueError("地图目录包含无效记录")
        sid, mode = row.get("sid"), row.get("mode")
        if not isinstance(sid, str) or not sid.strip() or type(mode) is not int or mode < 0:
            raise ValueError("地图目录包含无效的 SID 或原生 mode")
        identity = (sid, mode)
        if identity in identities:
            raise ValueError(f"游戏返回了重复的地图身份 {sid}（mode {mode}）")
        identities.add(identity)
    return {"catalog_version": FORMAT, "bridge": hello.get("bridge"), "maps": maps}
