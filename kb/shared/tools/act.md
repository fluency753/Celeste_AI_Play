# 高级动作与计划文件（按需）

基础按键见 /kb/shared/tools.md；本文用于摇杆、TAS、计划文件与轨迹比较。

可显式使用TAS按键输入格式 `input_format="celeste_tas"`，也可在JSON计划对象里写 `"input_format":"celeste_tas"`（旧会话工具没有新参数时用计划字段）。此格式下C是第二冲刺、S暂停、O确认，不能与下述本项目格式混用；须agent剧情模式与桥接1.0.20。/workspace/game/tas.py帮助显式读取纯输入区和生成窗口，动作返回来源游标与未执行后缀；不执行脚本命令、不自动补帧。模拟转换只支持游戏按键，不能表达的菜单等输入明确拒绝。

- `inputs` 是按顺序执行的按键段，每段写作 `"帧数,按键,按键..."`。只写帧数表示这些帧什么都不按，例如 `"5"`。一次 `{tool:act}` 的帧数下限与上限按本次设置，见 `{tool:act}` 的工具说明与观测开头的"当前 act 帧数范围"；不足下限会被退回、不消耗帧，自动重试重算出的计划不足时由主控在末尾补空帧。
- 按键：方向 `L` `R` `U` `D`，跳 `J`，冲刺 `X`，crouch dash `Z`（以下蹲姿态冲刺），抓墙 `G`，交互 `T`；`K`、`Y`、`V` 是第二个跳、冲刺、crouch dash 键。摇杆 `A:角度` 是推满的左摇杆：角度以度为单位、逆时针（0 右、90 上、180 左、270 下），方向分量为 (cos, sin)，出现时取代 `L` `R` `U` `D`；`A:x:y` 直接给出左摇杆值（x 向右、y 向上为正，各在 -1～1 之间，按单精度原样写入，长度不必是 1），用于复现 CelesteTAS 各 AnalogMode 量化后的摇杆向量，`/workspace/game/tas.py` 的转换会按 AnalogMode 算出它；`L` `R` `U` `D` 是数字输入，斜向时两个分量都是 1。
- `C` 确认，两种剧情模式都可用：auto 模式下画面冻结等确认（如拿到磁带、吃心后）时主控先替你按，按了仍卡住才交回由你处理；agent 模式主控不代按；速通模式与 agent 模式另开放 `B` 返回、`P` 暂停、`N` 日志（暂停菜单的选项与 Mod 选项由主控拦截）。`menu`／`pauseMenu` 报告菜单状态，`ui` 报告 Poem 显示或结算 `confirmReady`。旧桥接可能没有 `ui`。
- 跳和冲刺是"按下"触发的：一直按住只算一次。要再按一次，中间至少松开 1 帧；或者换第二个键（按住 J 时按下 K 也算一次新的按下）。
- 跳和冲刺有约 5 帧的输入缓冲：提前几帧按下并按住，到能起跳或冲刺的那一帧会自动生效。
- `stop_on`（可选）：`death` 死亡、`room` 换房间、`land` 落地（起跳前站在地上的那一帧不算，离地后再落地才触发）、`refill` 冲刺恢复、`uncontrollable` 角色不可操作、`controllable` 角色可操作、`complete` 通关、`story_input` 到达剧情输入节点、`story_decision` 到达剧情决策机会；默认 `["death", "room", "complete"]`。death 总会生效；agent 剧情模式还会自动加上 story_input、story_decision（TAS 格式除外）及可操作时的 uncontrollable；agent 模式已登记通关后，不再用 complete 反复截断结算输入。触发后立即停下，剩余按键不执行。
- `controllable` 和 `uncontrollable` 都会检查动作开始时的状态。若条件当时已满足，`act` 立即返回 `consumed=0`。例如攀墙教学提示可见且观测 `controllable=true` 时，直接用 `act` 发送攀墙输入，省略 `stop_on` 中的 `controllable`。
- `plan_file`：把按键段写进工作区里的 JSON 文件，调用 `{tool:act}` 时传 `plan_file`（工作区里的路径）代替 `inputs`。文件也可以写成对象 `{"inputs": [...], "expect": [...], "tolerance": 1}`：`expect` 每帧一项，是这一帧推进之后 Madeline 的预期位置 `[x, y]`（`null` 表示这一帧不检查），实际与预期相差超过 `tolerance` 像素就在那一帧停下（`deviate`）。
- 返回内容：实际执行了多少帧、停止原因、事件、取样轨迹（帧, x, y, vx, vy, 状态, 冲刺数, 是否着地），以及新的观测。开了节省上下文时返回内容更简短（轨迹不写列名、实体只列起止位置不同的、同一房间里省略每次都一样的部分），省略了什么写在 `{tool:act}` 的工具说明里。

## 计划内自动重试（有程序通道时）

plan_file 对象可带 `retry={"command":"python3 planner.py","max":3,"timeout_s":20,"on":["death","deviate"]}`。死亡、偏离或指定 done（输入用完但仍在本房间）后，主控在 /workspace 的断网程序通道运行 command；程序须读取最新观测并改写同一个计划文件，主控再执行，最多 max 次。重试不能更换输入格式；规划轮次受限时 retry 被忽略，无容器时拒绝。`command` 最多 500 字符（长的写成脚本）；`max` 默认 3、`timeout_s` 默认 20 秒，上限按本次设置（默认 5 次、60 秒）；程序从环境变量 `CELESTE_PLAN_FILE` 得到计划文件路径，重试原因、偏差与已执行帧数见 `/workspace/game/retry.json`。本次程序门禁与限额仍生效。

## TAS 格式切换与继续输入

这些是本项目的按键映射，与 CelesteTAS 的字母并不完全一致，不能直接照搬 TAS 的 S、O、C 等键义。
读取 TAS 时可显式选择 `input_format="celeste_tas"`（也可写在 JSON 计划里，适用于保留旧工具签名的会话），不要手工逐字替换。支持方向LRUD、J/K双跳、X/C双冲刺、Z/V双蹲冲、G/H双抓、S暂停、Q重试、N日志、O确认及共享菜单绑定。尤其TAS的C是第二冲刺，本项目格式的C才是确认。模拟按游戏绑定换算：J 同时是确认、X 同时是交互与返回、C 同时是返回，S 暂停、O 确认、N 日志（同时是交互）；`F` 摇杆按 AnalogMode 换成 `A:x:y`（要用 celeste_ai 窗口）。`StunPause`/`EndStunPause`（Input 模式）与 `SkipInput` 按 CelesteTAS 展开，`SaveAndQuitReenter` 记为保存并退出再继续的边界；独立方向通道、自定义键、Q 重试与其他脚本命令不支持，不是完整TAS脚本语言。
`/workspace/game/tas.py` 提供 load(path,start_line=...,analog_mode=...)、window(document,offset,count,input_format=...)、frames_to_sim(frames)、to_sim(inputs)。前两者只生成计划，不操作游戏；不执行 console/Set/Read 等命令，需显式选取纯输入区（选区里的 AnalogMode 行会照算，选区之前的模式用 analog_mode 指定，CelesteTAS 默认 Ignore）。含 `F,角度,幅度` 摇杆行的窗口要用 input_format="celeste_ai"：按键照 to_sim 换算，摇杆按 CelesteTAS 同样的算法换成 `A:x:y` 原值；这种窗口同样带来源游标，remaining_inputs 也是 celeste_ai 格式。`StunPause`…`EndStunPause`（Input 模式）展开成每 2 个游玩帧之前一次「暂停 1 帧 + 确认 10 帧」，执行含暂停或保存并退出的窗口用 `transition_input="plan"`（否则在失去控制的那一帧停下）；`SaveAndQuitReenter` 记成确认之后的 31 帧退出遮罩，窗口在这里截止（`input_source.save_quit_reenter`），标题画面、选存档与「继续」在游戏里自己操作，重新进入后用 window(offset=next) 接着下一窗。模拟转换拒绝不能表达的菜单键。
TAS动作及{tool:observe}不自动播放转场、重生或剧情；自己用TAS输入或空帧推进。input_cursor.next 是选定输入文档从 0 开始的帧偏移，不是源文件行号；用同一 load 文档和 window(offset=next) 生成下一窗，或把 remaining_inputs 写入仍声明 celeste_tas 的 JSON。旧工具不能把剩余数组直接交给默认 inputs。观察与规划回放不推进游标。切换格式前，先用原格式显式执行一帧空输入松键；这是真实的一帧，须放在准备边界或计入比较，不靠切换格式制造按下边沿。
`{tool:cutscene}` 是你显式调用的便利动作；也可用 `{tool:act}` 直接操作对白或选项，选择前先读可见选项。
以下自动播放说明仅适用于celeste_ai：主控可继续播放无需选择的逐字对白与转场。agent 模式在死亡或房间重试后的重生阶段先交回；普通死亡可由你显式发送 C 确认缩短部分动画，也可调用 observe / cutscene(watch) 选择有界等待，不强制先等完动画。主控不会替你发送菜单或确认输入。watch 返回“没有待处理剧情”不能作为阻塞依据；已知刚死亡/重试时，核对画面并选择确认或有总帧数上限的短段空输入继续恢复。celeste_tas始终由显式输入推进。
