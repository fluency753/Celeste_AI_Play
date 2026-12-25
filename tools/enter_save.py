"""原生存档载入与菜单导航；默认载入后保持冻结，不退出或重启章节。

只依据桥接报告的菜单状态做决定，不看画面。用法：
    python tools/enter_save.py test --save-slot 10
    python tools/enter_save.py test --destination play --chapter 3 --leave-active
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.bridge_client import BridgeClient, summarize_obs
from tools.cutscene import NoExitOption, leave_level_by_pause_menu, skip_by_pause_menu, story_input, story_pending
from tools.menu_navigation import checked_step, MenuActionBlocked, MenuPromptRequired

QUIET = dict(image=False, entities=False, tiles=False, trajectory=False)


def step(c: BridgeClient, inputs: list[str], **extra) -> dict:
    return checked_step(c, inputs, **{**QUIET, **extra})


def press(c: BridgeClient, key: str, settle: int = 12) -> dict:
    return step(c, [f"1,{key}", str(settle)])


OFFICIAL_PREFIX = "Celeste/"
LAST_OFFICIAL_AREA = 10       # 官图在游戏的地图列表里是 0～10，排在所有 Mod 图前面


def area_id(sid: str | None) -> int | None:
    """官方章节的编号：Celeste/0-Intro → 0，Celeste/1-ForsakenCity → 1。
    Mod 图返回 None：它们的图名里也有编号（例如 StrawberryJam2021/1-Beginner/…），不能当成官方章节。"""
    if sid == "Celeste/LostLevels":
        return 10
    if not str(sid).startswith(OFFICIAL_PREFIX):
        return None
    try:
        return int(str(sid).split("/", 1)[1].split("-", 1)[0])
    except (IndexError, ValueError):
        return None


PANEL_SIDES = {"A": "Normal", "B": "BSide", "C": "CSide"}   # 面板报告的 panelSide（AreaMode 的名字）
SIDE_ORDER = ("Normal", "BSide", "CSide")                     # 面板里各面从左到右的顺序（OuiChapterPanel.Reset）


def press_toward(c: BridgeClient, area: int, chapter: int) -> dict:
    """选章页上朝官方章节 chapter 按一步。左右只在当前图集里移动；停在 Mod 图的图集时先按上，换到前一个图集，
    官图排在最前面，一直往上就能到（换一次图集的动画约 30～50 帧）。"""
    if area > LAST_OFFICIAL_AREA:
        return press(c, "U", settle=60)
    return press(c, "R" if chapter > area else "L", settle=20)


def different_save(obs, name, slot):
    save = obs.get('save') or {}
    return (save.get('name') is not None and save['name'] != name) or (
        slot is not None and save.get('slot') != slot)


def leave_level(c: BridgeClient, obs: dict, save_name: str, *, wrong_save: bool) -> dict:
    """离开现在这个关卡，回到地图。存档停在合集的 Mod 图里时，暂停菜单只有“返回大厅”，没有“返回地图”：
    选“保存并退出”再载入还是这张图，所以停下说明，不来回重试。"""
    sid = (obs.get("level") or {}).get("sid")
    if wrong_save or str(sid).startswith(OFFICIAL_PREFIX):
        return leave_level_by_pause_menu(c)
    try:
        return leave_level_by_pause_menu(c, allowed_exit_ids=("menu_pause_return",))
    except NoExitOption:
        raise RuntimeError(f"存档 {save_name} 停在 Mod 图 {sid} 里，这里的暂停菜单没有“返回地图”，换不到官图。"
                           "先在游戏里回到选章页（合集里的图先返回大厅），再重新开始") from None


def level_side(obs: dict) -> str:
    return (obs.get("level") or {}).get("side") or "A"


def _enter_save(c: BridgeClient, save_name: str, max_actions: int = 120, chapter: int | None = None,
               menu_speed: int = 4, should_stop=None, create_if_missing: bool = False,
               save_slot: int | None = None, cutscene_mode: str = 'auto', checkpoint: int = 0,
               destination: str = 'play', side: str | None = None) -> dict:
    """chapter 为章节编号（0 序章、1 被遗弃之城、2 旧址）；None 表示进入选章页当前选中的章节。
    也可以从通关之后接着用：结算画面、回到地图、选下一章、进入，一路处理到可操作的第一帧。
    checkpoint > 0（按段通关）：载入存档后，在关卡里或选章地图上用桥接的 enter_checkpoint 直接进入这一章的
    第 checkpoint 个检查点（与在选章面板里选它相同，没到过的检查点也能进；需要桥接 1.0.6）。
    menu_speed：等待菜单切换与载入时每次渲染推进几帧（开跑前用 4 省时间；正式运行中途换章时用 1，录像不快进）。"""
    if create_if_missing and not c.call("hello").get("create_save"):
        raise RuntimeError("新建存档需要 CelesteAIBridge 0.12.4 或更新版本，请更新桥接 Mod。")
    if checkpoint and chapter is None:
        raise ValueError("进入检查点需要指定章节")
    # side：None = 原来的 A 面行为（不核对面）；明确给出 A／B／C 时进入后核对关卡的面（计划里有 B／C 面时主控都会给）
    if side is not None and side not in PANEL_SIDES:
        raise ValueError(f"面须为 A、B 或 C，不是 {side!r}")
    if side in ('B', 'C') and (chapter is None or checkpoint):
        raise ValueError("进入 B／C 面需要指定章节，且只从章节开头进入（检查点分段只支持 A 面）")
    stop_at_chapter_select = destination == 'chapter_select'
    if destination != 'play' and (chapter is not None or checkpoint):
        raise ValueError('仅进入存档时不指定章节或检查点，由智能体自行导航')
    obs = c.call("activate", entities=False, tiles=False)["obs"]
    teleport = bool(checkpoint)     # 还要传送到检查点
    if teleport and not c.call("hello").get("checkpoints"):
        raise RuntimeError("按段通关（进入任意检查点）需要 CelesteAIBridge 1.0.6 或更新版本，请更新桥接 Mod。")
    native_started = False
    tried_skip: set[str] = set()
    vignette_tries = 0
    selected_save_slot = save_slot
    side_panel = SidePanel(c, side) if side is not None and chapter is not None and not checkpoint else None
    panel_animation = PanelAnimation(c)
    for _ in range(max_actions):
        if should_stop is not None and should_stop():
            return obs
        scene = obs.get("scene")
        menu = obs.get("menu") or {}
        loaded = (obs.get("save") or {}).get("name")
        wrong_save = different_save(obs, save_name, selected_save_slot)
        if create_if_missing and not native_started:
            wrong_save = True  # 同名的已加载存档也不能代替显式新建
        if destination == 'loaded':
            if scene in {'Level', 'IntroVignette', 'LevelEnter'}:
                if wrong_save:
                    raise RuntimeError('载入已停止：当前关卡属于其他存档，不自动退出或切换')
                return obs
            if not wrong_save and scene == 'Overworld' and not menu.get('next') and menu.get('current') in {'OuiChapterSelect','OuiChapterPanel'}:
                return obs  # 原生载入没有在玩章节；保留地图，不代选一章。
        if obs.get('pauseHint'):
            matches_chapter = chapter is None or area_id((obs.get('level') or {}).get('sid')) == chapter
            if destination == 'play' and not teleport and not wrong_save and matches_chapter and (side is None or level_side(obs) == side):
                return obs
            raise MenuPromptRequired({'obs': obs, 'result': {'consumed': 0, 'planned': 0}})
        if teleport and not wrong_save and loaded is not None and (
                scene == "Level" or (scene == "Overworld" and not menu.get("next")
                                     and menu.get("panelReady") is not False
                                     and menu.get("current") in ("OuiChapterSelect", "OuiChapterPanel"))):
            c.call("enter_checkpoint", chapter=chapter, checkpoint=checkpoint)
            teleport = False
            obs = step(c, ["10"], speed=menu_speed)["obs"]  # 开始载入：之后按下面的流程等到可操作
            continue
        if cutscene_mode == 'agent' and not stop_at_chapter_select and not wrong_save and not teleport and story_pending(obs):
            if scene != 'Level' or chapter is None or area_id((obs.get('level') or {}).get('sid')) == chapter:
                return obs

        # 进入关卡之后的部分会被录像：一律按正常速度推进，剧情用暂停菜单跳过
        if scene == "Level":
            level = obs["level"]
            elsewhere = stop_at_chapter_select or wrong_save or (chapter is not None and area_id(level.get("sid")) != chapter)
            if side_panel is not None and not elsewhere and level_side(obs) != side:
                if side_panel.confirmed:
                    # 面板里确认的是目标面，进来的却是别的面：停下报告，不再退出重进
                    raise RuntimeError(f"进入的是第 {chapter} 章的 {level_side(obs)} 面，不是要求的 {side} 面；已停下，没有继续")
                elsewhere = True            # 停在同一章的别的面里（续跑、换章）：先返回地图，再在面板里选面
            if level.get("skippingCutscene"):
                if story_input(obs) or level.get("paused") or obs.get("pauseMenu"):
                    if not elsewhere:
                        return obs
                    raise RuntimeError(f"等待剧情跳过时遇到待输入界面，已停止：\n{summarize_obs(obs)}")
                # 跳过淡出时，桥接可能提前报告角色可操作。
                active = obs.get("controllable")
                reply = step(c, ["1" if active else "30"], speed=1,
                             stop_on=["story_input"] if active else ["controllable", "story_input"])
                obs = reply["obs"]
                result = reply["result"]
                if not (result.get("consumed") or result.get("loadingFrames")):
                    raise RuntimeError(f"等待剧情跳过时没有取得新帧，已停止：\n{summarize_obs(obs)}")
                continue
            if elsewhere and (obs.get("controllable") or level.get("paused")):
                obs = leave_level(c, obs, save_name, wrong_save=wrong_save)  # 在别的存档或别的章节里：先返回地图
                continue
            # 桥接 1.0.3 起"可操作"只看角色的真实状态，剧情刚开始的几帧也算可操作：自动跳过剧情时先试着跳过再交出
            if obs.get("controllable") and (cutscene_mode == 'agent' or not level.get("inCutscene")
                                            or level["room"] in tried_skip):
                return obs
            if level["inCutscene"] and level["room"] not in tried_skip:
                skipped, obs, _, reason = skip_by_pause_menu(c)
                # no_pause 是入场动画期间的暂时状态，不能记成该房间已处理。
                if skipped or reason == "no_skip":
                    tried_skip.add(level["room"])
                if skipped:
                    continue
                if (obs.get('level') or {}).get('dialogChoices'):
                    return obs
                if reason == "no_pause":
                    # 这一刻打不开暂停菜单：推进几帧再试。已经可操作时不能用"直到可操作"截断——桥接的截断条件
                    # 开始时就满足就一帧都不推进，关卡又是冻结的，会原地空转到步数用完
                    stops = ["uncontrollable"] if obs.get("controllable") else ["controllable"]
                    obs = step(c, ["10"], stop_on=stops)["obs"]
                    continue
            obs = step(c, ["120"], stop_on=["controllable"])["obs"]
            continue

        if scene == "IntroVignette":
            if vignette_tries < 3:  # 开场刚淡入时可能还不接受暂停，隔半秒再试
                vignette_tries += 1
                skipped, obs, _, _ = skip_by_pause_menu(c)
                if skipped:
                    continue
            obs = step(c, ["30"])["obs"]
            continue

        if scene == "LevelEnter":
            obs = press(c, "C", settle=30)["obs"]  # 第一次进入章节时的明信片：按确认继续
            continue

        if scene == "AreaComplete":
            obs = press(c, "C", settle=30)["obs"]  # 章节结算画面：等动画走完后按确认回到地图
            continue

        if scene != "Overworld" or menu.get("next"):
            obs = step(c, ["10"], speed=menu_speed)["obs"]  # 加载或菜单切换中
            continue

        current = menu.get("current")
        if after := panel_animation.wait(obs):
            obs = after
            continue
        if stop_at_chapter_select and not wrong_save and current == 'OuiChapterSelect':
            return obs
        if stop_at_chapter_select and not wrong_save and current == 'OuiChapterPanel':
            obs = press(c, 'B', settle=30)['obs']
            continue
        if wrong_save and current in ("OuiChapterSelect", "OuiChapterPanel"):
            obs = press(c, "B", settle=30)["obs"]  # 别的存档的地图：退回主菜单，再从选档页选
        elif current == "OuiChapterSelect" and chapter is not None and menu.get("area", chapter) != chapter:
            obs = press_toward(c, menu["area"], chapter)["obs"]
        elif current == "OuiChapterPanel" and chapter is not None and menu.get("panelArea", chapter) != chapter:
            obs = press(c, "B", settle=30)["obs"]  # 打开的是别的章节面板：退回选章页
        elif current == "OuiChapterPanel" and side_panel is not None:
            obs = side_panel.step(obs)            # B／C 面：在面板里按原生步骤选面、从开头进入
        elif (current == "OuiChapterPanel" and chapter is not None and side is None
              and menu.get("panelSide") not in (None, "Normal")):
            # 要进 A 面，面板却停在 B／C 面（刚从那一面返回地图）：先退回选面、左移到 A 面，再按原来的步骤进入
            obs = press(c, "L" if menu.get("panelSelectingMode") else "B", settle=PANEL_SETTLE)["obs"]
        elif current in ("OuiTitleScreen", "OuiMainMenu", "OuiChapterSelect", "OuiChapterPanel"):
            obs = press(c, "C", settle=30)["obs"]
        elif current == "OuiFileSelect":
            if native_started:
                obs = step(c, ['10'], speed=menu_speed)['obs']
                continue
            if create_if_missing:
                created = c.call('create_save', name=save_name)
                selected_save_slot = created['slot']
                native_started = True
                obs = c.call('observe', **QUIET)['obs']
                continue
            obs = handle_file_select(c, obs, save_name, save_slot=save_slot)
        else:
            obs = step(c, ["10"])["obs"]
    raise RuntimeError(f"未能在 {max_actions} 步内进入存档 {save_name}：\n{summarize_obs(obs)}")


def enter_save(c: BridgeClient, save_name: str, max_actions: int = 120, chapter: int | None = None,
               menu_speed: int = 4, should_stop=None, create_if_missing: bool = False,
               save_slot: int | None = None, cutscene_mode: str = 'auto', checkpoint: int = 0,
               stop_at_chapter_select: bool = False, side: str | None = None) -> dict:
    """进入并准备游玩章节；恢复存档请用 load_save_and_freeze，打开选章页请用 open_chapter_select。
    side：B／C 面时在章节面板里按原生步骤选面，从章节开头进入（见 SidePanel）；进入后核对关卡的面，不对就停下报错。"""
    if stop_at_chapter_select:
        raise ValueError('stop_at_chapter_select 已停用：打开选章地图请用 open_chapter_select；'
                         '恢复存档并立即冻结请用 load_save_and_freeze，不能先退出关卡')
    obs = _enter_save(c, save_name, max_actions, chapter, menu_speed, should_stop, create_if_missing,
                      save_slot, cutscene_mode, checkpoint, side=side)
    if side is not None and obs.get('scene') == 'Level' and not (should_stop is not None and should_stop()):
        level = obs.get('level') or {}
        if area_id(level.get('sid')) != chapter or level_side(obs) != side:
            raise RuntimeError(f"进入的地图是 {level.get('sid')} {level_side(obs)} 面，不是第 {chapter} 章的 {side} 面；已停下")
    return obs


MAP_MENUS = ("OuiChapterSelect", "OuiChapterPanel")
PANEL_SETTLE = 40          # 章节面板切换 A/B 面与检查点列表要半秒（OuiChapterPanel.SwapRoutine），期间不接受按键
CONFIRM_WAIT = 90          # 面板确认进入后 0.7 秒（StartRoutine）才开始载入；超过这么多帧还停在面板才重按确认
PANEL_PROGRESS_FRAMES = 1200


class PanelAnimation:
    """Wait in neutral while the native chapter panel is busy with animation or entry."""

    def __init__(self, client):
        self.client = client
        self.since = None

    def wait(self, obs, *, speed=1):
        menu = obs.get('menu') or {}
        if menu.get('current') != 'OuiChapterPanel' or menu.get('panelReady') is not False:
            self.since = None
            return None
        frame = obs['frame']
        if self.since is None:
            self.since = frame
        if frame - self.since >= PANEL_PROGRESS_FRAMES:
            raise RuntimeError('章节面板长时间未就绪，没有进入')
        after = step(self.client, [str(min(20, PANEL_PROGRESS_FRAMES - (frame - self.since)))], speed=speed)['obs']
        current = after.get('menu') or {}
        if (after.get('scene') == 'Overworld' and current.get('current') == 'OuiChapterPanel'
                and not current.get('next') and current.get('panelReady') is False and after['frame'] == frame):
            raise RuntimeError('等待章节面板时没有取得新帧，没有进入')
        return after


class SidePanel:
    """在章节面板里选 B／C 面并从章节开头进入，按原生 OuiChapterPanel 的行为（只按观测到的状态决定，不看画面）：
    - 选面状态（panelSelectingMode）下左右在已解锁的面之间移动：A、B、C 从左到右，panelSide 就是光标所在的面
      （B 面要该章磁带，C 面要 UnlockedModes ≥ 3，没解锁的面不在列表里）。从地图返回时面板停在刚玩过的那一面。
    - 选面状态下确认：这一面存档里没有到过的检查点时直接开始（StartRoutine）；有检查点时先切到检查点列表
      （SwapRoutine，半秒内不接受按键）。列表第一项是章节开头；这一面没通关时光标停在最后一项，通关过停在开头。
      这里左移到第 0 项（开头）再确认，所以总是从章节开头进入。
    - 面板只在空闲（Focused）时接受按键：返回地图后的成绩动画、切换动画期间按下的键被忽略，下一次按观测重按。
      确认开始后面板立刻不再接受按键，0.7 秒后才开始载入：先等 CONFIRM_WAIT 帧，仍停在同一状态才重按（重按不会再进一次）。
    - 就绪时只信原生面列表，动画期间空等。旧桥接用观测帧限制同一状态下的尝试。"""
    def __init__(self, client, side: str):
        self.client, self.side, self.want = client, side, PANEL_SIDES[side]
        self.confirmed = False      # 已在目标面上按过确认（之后进了别的面就是出错，停下）
        self.state_since = self.confirm_frame = None
        self.last_state = None

    @staticmethod
    def _state(menu):
        return (menu.get("panelSelectingMode"), menu.get("panelSide"), menu.get("panelCheckpoint"))

    def step(self, obs: dict) -> dict:
        menu = obs.get("menu") or {}
        state = self._state(menu)
        frame = obs["frame"]
        ready = menu.get("panelReady")
        available = menu.get("panelModes")
        if state != self.last_state:
            self.last_state, self.state_since = state, frame
            self.confirm_frame = None
        if ready is None and frame - self.state_since >= PANEL_PROGRESS_FRAMES:
            raise RuntimeError(f"章节面板长时间没有进展，未能选到 {self.side} 面，没有进入")
        if ready is None and self.confirm_frame is not None and frame - self.confirm_frame < CONFIRM_WAIT:
            after = step(self.client, ["20"], speed=1)["obs"]
            if after.get("scene") == "Overworld" and after["frame"] == frame:
                raise RuntimeError("等待章节面板时没有取得新帧，没有进入")
            return after
        order = SIDE_ORDER
        if ready is True and isinstance(available, list):
            if self.side not in available:
                raise RuntimeError(f"选不到 {self.side} 面：就绪的章节面板未列出该面，没有进入")
            order = tuple(PANEL_SIDES[side] for side in available if side in PANEL_SIDES)
        selecting, at, index = state
        if not selecting:
            if at != self.want:
                key = "B"        # 停在别的面的检查点列表：先退回选面
            elif type(index) is not int:
                raise RuntimeError("章节面板没有报告选中的检查点，没有进入")
            else:
                key = "L" if index > 0 else "C"       # 列表第一项是章节开头
        elif at == self.want:
            key = "C"
        elif at not in order:
            raise RuntimeError(f"章节面板报告的面 {at!r} 无法识别，没有进入")
        else:
            key = "R" if order.index(self.want) > order.index(at) else "L"
        if key == "C":
            self.confirmed, self.confirm_frame = True, frame
        after = press(self.client, key, settle=PANEL_SETTLE)["obs"]
        next_menu = after.get("menu") or {}
        if (after.get("scene") == "Overworld" and next_menu.get("current") == "OuiChapterPanel"
                and not next_menu.get("next") and self._state(next_menu) == state):
            if next_menu.get("panelReady") is True:
                raise RuntimeError(f"就绪的章节面板未响应 {key} 输入，没有进入")
            if after["frame"] == frame:
                raise RuntimeError("操作章节面板时没有取得新帧，没有进入")
        return after


def travel_to(c: BridgeClient, save_name: str, chapter: int, panel_slot, *, save_slot: int | None = None,
              cutscene_mode: str = 'auto', should_stop=None, max_actions: int = 160, on_map=None) -> dict:
    """主控代为换图（智能体的 travel 请求），按玩家的那几步走，全程正常速度、录像不快进：
    关卡里用暂停菜单"返回地图"（游戏照常保存进度），结算画面先确认；回到地图、存档写完后，在选章页左右选到第 chapter 章，
    打开章节面板，选 A 面，确认后在检查点列表里左右选到目标、确认进入，再照常走到第一帧可操作（入场明信片、开场剧情按剧情模式处理）。
    panel_slot(map_obs) -> (序号, 列表长度)：目标在面板检查点列表里的位置，回到地图、存档写完后调用一次（调用方据此重读存档；
    列表第一项是章节开头，之后是存档里到过的检查点）。面板实际列出的项数与此不符时停下，不猜。
    目标是否已解锁由调用方按存档核对；离开关卡与进入目标的许可由调用方给（controller_navigation）。
    on_map(obs)：回到地图、开始选章之前，用这一帧地图观测回调一次（调用方据此确认已离开原关卡）。
    面板只在空闲（Focused）时接受按键：返回地图后的成绩动画、面板切换期间按下的键游戏直接忽略，这里按观测到的状态重按；
    确认进入后面板立刻不再接受按键，重按不会再进一次。"""
    obs = c.call("observe", **QUIET)["obs"]
    target = None
    confirms = waited = 0
    panel_animation = PanelAnimation(c)
    for _ in range(max_actions):
        if should_stop is not None and should_stop():
            return obs
        scene, menu = obs.get("scene"), obs.get("menu") or {}
        if confirms and scene != "Overworld":
            break                                      # 已开始载入目标章节
        if scene in ("Level", "IntroVignette"):
            obs = leave_level_by_pause_menu(c, allowed_exit_ids=("menu_pause_return", "intro_vignette_quit"))
            continue
        if scene == "AreaComplete":
            obs = press(c, "C", settle=30)["obs"]       # 结算画面：确认后回到地图
            continue
        current = menu.get("current")
        if scene != "Overworld" or menu.get("next") or obs.get("saving"):
            obs = step(c, ["10"], speed=1)["obs"]       # 转场、载入、存档写入中
            continue
        if current not in MAP_MENUS:
            raise RuntimeError(f"现在停在 {current}，不是选章地图，没有换图")
        if target is None:
            if (obs.get("save") or {}).get("name") != save_name or (
                    save_slot is not None and (obs.get("save") or {}).get("slot") != save_slot):
                raise RuntimeError("当前载入的不是本次任务的存档，没有换图")
            if on_map is not None:
                on_map(obs)
            target = tuple(panel_slot(obs)) if callable(panel_slot) else tuple(panel_slot)
        want, count = target
        if after := panel_animation.wait(obs):
            obs = after
            continue
        if current == "OuiChapterSelect":
            area = menu.get("area")
            if type(area) is not int:
                raise RuntimeError("选章页没有报告光标所在的章节，没有换图")
            obs = (press(c, "C", settle=30) if area == chapter else press_toward(c, area, chapter))["obs"]
            continue
        if menu.get("panelArea") != chapter:
            obs = press(c, "B", settle=30)["obs"]        # 打开的是别的章节面板（返回地图后停在刚离开的那一章）：退回选章页
            continue
        if menu.get("panelSide") != "Normal" and not menu.get("panelSelectingMode"):
            obs = press(c, "B", settle=PANEL_SETTLE)["obs"]   # 停在别的面（B/C 面）的检查点列表：先退回选面
            continue
        if menu.get("panelSelectingMode"):
            if menu.get("panelSide") != "Normal":
                obs = press(c, "L", settle=PANEL_SETTLE)["obs"]   # A 面在最左
                continue
            if count == 1:                               # 存档里这一章没有到过的检查点：确认即从开头进入
                if confirms and waited < CONFIRM_WAIT:
                    obs = step(c, ["10"], speed=1)["obs"]
                    waited += 10
                    continue
                confirms, waited = confirms + 1, 0
            obs = press(c, "C", settle=PANEL_SETTLE)["obs"]
        else:
            listed = menu.get("panelCheckpointCount")
            if listed != count:
                raise RuntimeError(f"章节面板列出 {listed} 项，按存档应为 {count} 项（开头加到过的检查点），没有进入")
            at = menu.get("panelCheckpoint")
            if type(at) is not int:
                raise RuntimeError("章节面板没有报告选中的检查点，没有进入")
            if at != want:
                obs = press(c, "R" if want > at else "L", settle=PANEL_SETTLE)["obs"]
                continue
            if confirms and waited < CONFIRM_WAIT:
                obs = step(c, ["10"], speed=1)["obs"]    # 确认后约 0.7 秒才开始载入：先等，仍停在面板才重按
                waited += 10
                continue
            confirms, waited = confirms + 1, 0
            obs = press(c, "C", settle=PANEL_SETTLE)["obs"]
        if confirms > 6:
            raise RuntimeError("在章节面板上确认进入后一直没有开始载入，没有换图")
    else:
        raise RuntimeError(f"未能在 {max_actions} 步内进入目标：\n{summarize_obs(obs)}")
    return _enter_save(c, save_name, max_actions, chapter, 1, should_stop, False, save_slot, cutscene_mode, 0)


def open_chapter_select(c: BridgeClient, save_name: str, *, save_slot: int | None = None,
                        max_actions: int = 120, menu_speed: int = 4, should_stop=None) -> dict:
    """明确退出当前章节并打开指定存档的选章地图；不得用于恢复关卡进度。"""
    return _enter_save(c, save_name, max_actions=max_actions, save_slot=save_slot, menu_speed=menu_speed,
                       should_stop=should_stop, cutscene_mode='agent', destination='chapter_select')


class _LoadOnlyClient:
    """Decorate only this macro's requests; do not replace the connection's authoritative permissions."""
    def __init__(self, client):
        self.client = client

    def call(self, cmd, **options):
        if cmd == 'step':
            options['stop_on'] = list(dict.fromkeys([*options.get('stop_on', []), 'chapter_loaded']))
        return self.client.call(cmd, **options)


def load_save_and_freeze(c: BridgeClient, save_name: str, *, save_slot: int,
                         max_actions: int = 120, menu_speed: int = 4, should_stop=None) -> dict:
    """只按原生继续载入指定存档，首次进入章节即冻结；不退出、不重启、不选章或跳剧情。

    存档没有进行中的章节时，返回原生选章菜单，不自行选择章节。返回值保留实际 scene。
    """
    if type(save_slot) is not int or save_slot < 0:
        raise ValueError('载入后冻结须指定非负整数存档槽位')
    if c.call('hello').get('chapter_loaded_stop') is not True:
        raise RuntimeError('载入后立即冻结需要支持 chapter_loaded_stop 的新版桥接；未发送游戏输入')
    return _enter_save(_LoadOnlyClient(c), save_name, max_actions=max_actions, save_slot=save_slot,
                       menu_speed=menu_speed, should_stop=should_stop, cutscene_mode='agent', destination='loaded')


def to_file_select(c: BridgeClient, max_actions: int = 120, menu_speed: int = 4, *,
                   target_save: str | None = None, target_slot: int | None = None) -> dict:
    """从任意画面退回选档页（光标停在存档列表上，没有选中任何存档）。
    录制开局之前用：这一段不进录像，所以可以快进；之后从选档页开始录，选存档、进章节都按正常速度。"""
    obs = c.call("activate", entities=False, tiles=False)["obs"]
    panel_animation = PanelAnimation(c)
    for _ in range(max_actions):
        scene = obs.get("scene")
        menu = obs.get("menu") or {}
        if scene == "Level":
            level = obs["level"]
            if obs.get("controllable") or level.get("paused"):
                obs = leave_level(c, obs, target_save or '', wrong_save=(
                    target_save is None or different_save(obs, target_save, target_slot)))
                continue
            if level.get("inCutscene") and not level.get("skippingCutscene"):
                skipped, obs, _, _ = skip_by_pause_menu(c)
                if skipped:
                    continue
            obs = step(c, ["120"], stop_on=["controllable"], speed=menu_speed)["obs"]
            continue
        if scene == "IntroVignette":
            skipped, obs, _, _ = skip_by_pause_menu(c)
            if not skipped:
                obs = step(c, ["30"])["obs"]
            continue
        if scene in ("LevelEnter", "AreaComplete"):
            obs = press(c, "C", settle=30)["obs"]
            continue
        if scene != "Overworld" or menu.get("next"):
            obs = step(c, ["10"], speed=menu_speed)["obs"]
            continue
        current = menu.get("current")
        if after := panel_animation.wait(obs, speed=menu_speed):
            obs = after
            continue
        if current == "OuiFileSelect":
            if not menu.get("slotSelected"):
                return obs
            obs = press(c, "B", settle=20)["obs"]
        elif current in ("OuiChapterSelect", "OuiChapterPanel"):
            obs = press(c, "B", settle=30)["obs"]  # 退回选章页 / 主菜单
        elif current in ("OuiTitleScreen", "OuiMainMenu"):
            obs = press(c, "C", settle=30)["obs"]  # 标题画面 → 主菜单 → "攀登"进选档页
        else:
            obs = step(c, ["10"], speed=menu_speed)["obs"]
    raise RuntimeError(f"未能在 {max_actions} 步内退回选档页：\n{summarize_obs(obs)}")


def handle_file_select(c: BridgeClient, obs: dict, save_name: str, *, save_slot: int | None = None) -> dict:
    menu = obs["menu"]
    targets = [s["index"] for s in menu["slots"] if s["exists"] and s["name"] == save_name
               and (save_slot is None or s.get('fileSlot',s['index']) == save_slot)]
    if len(targets) != 1:
        raise RuntimeError(f"选档页里找不到名为 {save_name} 的存档")
    target = targets[0]
    if menu["slotSelected"]:
        if menu["slotIndex"] != target:
            return press(c, "B", settle=20)["obs"]  # 选错了槽位，退回
        if menu.get("buttonIndex", 0) != 0:
            return press(c, "U")["obs"]  # 回到第一个按钮（继续/开始）
        return press(c, "C", settle=30)["obs"]

    diff = target - menu["slotIndex"]
    if diff:
        key = "D" if diff > 0 else "U"
        return step(c, [f"1,{key}", "10"] * abs(diff) + ["10"])["obs"]
    return press(c, "C", settle=30)["obs"]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("save", help="存档名，如 test、opus5.5")
    ap.add_argument("--port", type=int, default=47774)
    ap.add_argument("--destination", choices=('load', 'play', 'chapter-select'), default='load',
                    help="load（默认）原生载入并冻结；play 进入章节；chapter-select 明确退出关卡到选章地图")
    ap.add_argument("--save-slot", type=int, help="存档槽位；load 必填，避免选错同名存档")
    ap.add_argument("--chapter", type=int, help="章节编号：0 序章、1 被遗弃之城、2 旧址；默认进入选章页当前选中的章节")
    ap.add_argument("--leave-active", action="store_true", help="play/chapter-select 完成后保持接管；load 始终保持接管")
    args = ap.parse_args()
    if args.destination == 'load' and args.save_slot is None:
        ap.error('载入后冻结必须指定 --save-slot')
    if args.destination != 'play' and args.chapter is not None:
        ap.error('--chapter 只用于 --destination play')

    c = BridgeClient(port=args.port)
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from orchestrator.action_policy import controller_navigation
    try:
        with controller_navigation(c, slot=args.save_slot):
            if args.destination == 'load':
                obs = load_save_and_freeze(c, args.save, save_slot=args.save_slot)
            elif args.destination == 'chapter-select':
                obs = open_chapter_select(c, args.save, save_slot=args.save_slot)
            else:
                obs = enter_save(c, args.save, chapter=args.chapter, save_slot=args.save_slot)
            print(summarize_obs(obs))
            if args.destination != 'load' and not args.leave_active:
                c.call("deactivate")
    except (MenuActionBlocked, MenuPromptRequired) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
