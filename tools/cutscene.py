"""像玩家一样跳过剧情：按暂停键 → 在暂停菜单里移到"跳过剧情" → 确认。

只依据桥接报告的暂停菜单（按钮文本已在桥接里反查成对话键）做决定，每一步都真实推进游戏帧，
所以录像里会和手动操作一样出现暂停菜单与跳过时的转场。不能暂停或菜单里没有"跳过"时返回 False，
由调用方按正常速度继续播放这段剧情。
"""
from __future__ import annotations

from typing import Callable

from tools.menu_navigation import MenuActionBlocked, MenuPromptRequired, checked_step

SKIP_IDS = ("menu_pause_skip_cutscene", "intro_vignette_skip")
QUIET = dict(image=False, entities=False, tiles=False)

StepHook = Callable[[list[str], dict], None]


def story_pending(obs: dict) -> bool:
    if obs.get('scene') in {'IntroVignette', 'LevelEnter'}:
        return True
    if obs.get('scene') == 'OverworldLoader' and (obs.get('ui') or {}).get('type') == 'Postcard':
        return True
    level = obs.get('level') or {}
    return obs.get('scene') == 'Level' and not level.get('skippingCutscene') and bool(
        obs.get('pauseHint') or level.get('inCutscene') or level.get('dialogOpen') or level.get('dialogWaiting') or level.get('dialogChoices')
        or (not obs.get('controllable') and (obs.get('storyPlaybackState') or {}).get('state') == 'playing'))


def pause_blocks_story(obs: dict) -> bool:
    return bool(obs.get('pauseMenu') or ((obs.get('level') or {}).get('paused') and not obs.get('pauseHint')))


def story_input(obs: dict) -> str | None:
    """Bridge-provided input node; a cutscene flag by itself never requests input."""
    return obs.get('storyInput')


def story_decision(obs: dict) -> str | None:
    """Decision opportunity, distinct from a ready confirmation/choice input.

    Old bridges can still expose ready inputs, but cannot stop at the earlier
    pause-menu opportunity. Never infer that opportunity from stale flags.
    """
    return obs.get('storyDecision', story_input(obs))


def cutscene_skippable(obs: dict) -> bool:
    """当前是否处在可以尝试跳过的剧情里（序章开场，或关卡内的剧情且尚未在跳过中）。"""
    scene = obs.get("scene")
    if scene == "IntroVignette":
        return True
    level = obs.get("level") or {}
    return scene == "Level" and bool(level.get("inCutscene")) and not (level.get("skippingCutscene") or obs.get('pauseHint'))


def skip_by_pause_menu(client, on_step: StepHook | None = None, max_wait_frames: int = 60,
                       open_delay: int = 18, move_delay: int = 10) -> tuple[bool, dict, int, str]:
    """返回 (是否已选中跳过, 最新观测, 消耗的游戏帧数, 原因)。

    原因：skipped 已跳过；not_cutscene 当前不在剧情里；no_pause 这一刻打不开暂停菜单（稍后可再试）；
    no_skip 暂停菜单里没有"跳过"（这段剧情不能跳过）。

    open_delay / move_delay：菜单打开后、每次移动后停留的帧数，让录像里的操作节奏接近真人
    （默认约 0.3 秒与 0.17 秒）。
    """
    used = 0

    def step(inputs: list[str]) -> dict:
        nonlocal used
        try:
            reply = checked_step(client, inputs, speed=1, **QUIET)
        except (MenuActionBlocked, MenuPromptRequired) as exc:
            if on_step:
                on_step(inputs, exc.result)
            raise
        used += reply["result"]["consumed"] + reply["result"].get("loadingFrames", 0)
        if on_step:
            on_step(inputs, reply["result"])
        return reply["obs"]

    obs = client.call("observe", **QUIET)["obs"]
    if not cutscene_skippable(obs):
        return False, obs, used, "not_cutscene"

    menu = obs.get("pauseMenu")
    if menu is None:
        level = obs.get("level") or {}
        if obs.get("scene") == "Level" and not level.get("canPause", True):
            return False, obs, used, "no_pause"  # 这一刻不允许暂停（例如剧情锁定了暂停）
        obs = step(["1,P"])
        waited = 0
        while not (obs.get("pauseMenu") or {}).get("focused") and waited < max_wait_frames:
            obs = step(["2"])
            waited += 2
        menu = obs.get("pauseMenu")
        if not menu or not menu.get("focused"):
            return False, obs, used, "no_pause"
        if open_delay > 0:
            obs = step([str(open_delay)])
            menu = obs.get("pauseMenu") or menu

    target = next((it["index"] for it in menu["items"]
                   if it.get("id") in SKIP_IDS and it["selectable"] and not it["disabled"]), None)
    if target is None:
        obs = step(["1,B", "10"])  # 没有"跳过"：关掉菜单，回到剧情
        return False, obs, used, "no_skip"

    for _ in range(len(menu["items"]) + 2):
        selection = menu["selection"]
        if selection == target:
            break
        obs = step([f"1,{'D' if target > selection else 'U'}", str(max(1, move_delay))])
        menu = obs.get("pauseMenu") or menu
    else:
        obs = step(["1,B", "10"])
        return False, obs, used, "no_skip"

    obs = step(["1,C", "1"])
    return True, obs, used, "skipped"


class NoExitOption(RuntimeError):
    """暂停菜单里没有允许用的退出选项。"""


def leave_level_by_pause_menu(client, max_wait_frames: int = 60, *, allowed_exit_ids=None) -> dict:
    """在关卡里用暂停菜单"返回地图"（没有就选"保存并退出"），回到选章页。返回最新观测。"""
    def step(inputs: list[str]) -> dict:
        return checked_step(client, inputs, speed=1, **QUIET)["obs"]

    obs = client.call("observe", **QUIET)["obs"]
    menu = obs.get("pauseMenu")
    exit_ids = (('menu_pause_return','menu_pause_savequit','intro_vignette_quit')
                if allowed_exit_ids is None else tuple(allowed_exit_ids))
    if not exit_ids:
        raise ValueError('没有允许的退出操作')
    if obs.get('pauseHint'):
        raise MenuPromptRequired({'obs': obs, 'result': {'consumed': 0, 'planned': 0}})
    if menu is not None and not any(it.get("id") in exit_ids
                                     for it in menu["items"] if it["selectable"]):
        obs = step(["1,B", "20"])  # 停在别的子菜单里：先退回去
        menu = obs.get("pauseMenu")
    if menu is None:
        if (obs.get("level") or {}).get("paused"):
            obs = step(["1,B", "20"])  # 暂停中但没有可识别的菜单：先取消暂停
        waited = 0
        while (obs.get("level") or {}).get("canPause") is False and waited < 240:
            obs = step(["2"])  # 进章节的圆圈转场、换房间等还没结束时游戏不让暂停：等它结束（反正要离开关卡）
            waited += 2
        obs = step(["1,P"])
        waited = 0
        while not (obs.get("pauseMenu") or {}).get("focused") and waited < max_wait_frames:
            obs = step(["2"])
            waited += 2
        menu = obs.get("pauseMenu")
        if not menu:
            raise RuntimeError("打不开暂停菜单，无法离开关卡")
    ids = [it.get("id") for it in menu["items"]]
    wanted = next((key for key in exit_ids if key in ids),None)
    if wanted is None:
        raise NoExitOption('当前菜单没有可用的保存退出选项')
    target = next(it["index"] for it in menu["items"] if it.get("id") == wanted)
    for _ in range(len(menu["items"]) + 2):
        if menu["selection"] == target:
            break
        obs = step([f"1,{'D' if target > menu['selection'] else 'U'}", "6"])
        menu = obs.get("pauseMenu") or menu
    else:
        raise RuntimeError('菜单宏已停止：无法选中退出选项，保留当前菜单')
    obs = step(["1,C", "20"])
    # 选中后会弹出确认菜单：标题是同一个按钮文字（不可选），下面是"是 / 取消"，默认选中"是"
    for _ in range(3):
        menu = obs.get("pauseMenu")
        if not menu or not menu.get("focused") or not menu["items"]:
            break
        head = menu["items"][0]
        if head.get("id") != wanted or head["selectable"]:
            break
        yes = next((it["index"] for it in menu["items"] if it["selectable"] and not it["disabled"]), None)
        if yes is None:
            break
        for _ in range(len(menu['items']) + 2):
            if menu['selection'] == yes:
                break
            obs = step([f"1,{'D' if yes > menu['selection'] else 'U'}", "6"])
            menu = obs.get("pauseMenu") or menu
        else:
            raise RuntimeError('菜单宏已停止：无法选中退出确认，保留当前菜单')
        obs = step(["1,C", "30"])
    # 等关卡真正退出（擦除转场、保存），避免调用方在退出途中又按暂停
    for _ in range(60):
        if obs.get('scene')=='Overworld' or obs.get('scene') not in {'Level','LevelExit','IntroVignette','LevelEnter','OverworldLoader'}:
            break
        obs = step(["10"])
    if obs.get('scene') in {'Level','LevelExit','IntroVignette','LevelEnter','OverworldLoader'}:
        raise RuntimeError('菜单宏已停止：等待退出关卡超时，保留当前状态，不再重试')
    return obs
