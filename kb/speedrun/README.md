# 蔚蓝（Celeste）机制知识库 · 索引与约定

本知识库只回答"游戏规则是什么"：Madeline 的物理常量、状态机、每帧更新顺序、输入语义、实体行为。它**不包含**任何房间布局、路线、解法或收集品位置。所有内容都以文字、表格、公式和有序步骤描述，没有游戏源代码。

依据：Everest 修补后的 Celeste 1.4 程序集（反编译阅读）。凡是没有逐行核实、或由多处代码推断出的结论，都标注 **（未核实）** 或 **（推断）**。标（未核实）以外的条目经过人工对照，默认可用；实测不符时以实测为准。社区资料与代码不符时以代码为准（多数只是数帧口径不同）。

## 1. 文件索引

| 文件 | 内容 |
| --- | --- |
| `README.md`（本文件） | 单位与坐标约定、时间步长、碰撞箱、subpixel 模型、实体更新顺序、模拟器搭建指南 |
| `player_physics.md` | 核心：Player 全部常量、每帧更新顺序、各状态（Normal / Dash / Climb / DreamDash 等）的完整规则、碰撞回调、死亡与换房、Monocle 碰撞与平台运动 |
| `input.md` | 游戏侧的输入语义：按键"按下"与缓冲、抓取、方向与瞄准、8 向吸附、crouch dash；以及"哪一帧的输入决定什么" |
| `entities.md` | 序章、1A（Forsaken City）、2A（Old Site）里会遇到的实体类型：碰撞箱、计时、交互规则 |
| `shared/data.md`、`shared/tools.md` | 两种模式共用的坐标、观测要点和基本操作 |
| `shared/tools/observe/files.md` | 观测、轨迹和工作区数据的完整格式，按需查阅 |
| `shared/tools/observe/collision_matrix.md` | `/workspace/game/collision_matrix.py` 生成的文件型碰撞矩阵：生成方法、文件格式与 Python 查询接口（不含通行判断） |
| `techniques.md` | 移动技巧：Strawberry Jam 各训练场（Beginner→Grandmaster）与 celeste.ink 收录的全部原版技巧（super/hyper/wavedash/ultra/cornerboost/wallbounce/dream block tech 等）的条件、帧窗口、数值、harness 输入例、序章/1A/2A 可用性；SJ 各大厅技巧对照表；第 10 节是 CelesteTAS wiki 的最优输入与效率数据（攀爬效率表、最优 ultra、平地起步、计时器与撞墙保留的延伸用法） |
| `search_methods.md` | 搜索方法：为什么纯随机拼按键效率低，以及在有限知识下更高效地找出更优路线的七种做法（按状态去重的逐层搜索、评分、交叉熵法调整抽样、只在关键时刻分支、补全动作集、分段复用中间状态、对照真实游戏校准模拟器），每种都写原理、为什么有效、具体做法与伪代码、参数经验值、常见错误和配合方式；附组合流程与实现上的常见坑 |
| `chapter_map.md` | 速通模式的整章地图：主控写在 `/workspace/game/map/` 的整章官方地图（所有房间的边界、地形网格、实体与触发器）的格式与用法 |
| `mechanics.md` | 机制库：章节计时与 freeze frames（freeze frames 不计 IGT）、SJ 机制库（Library）全部小节的规则、后续章节实体（Theo、水母、泡泡、羽毛、云、岩浆块、弹球/河豚、水、月亮块）的交互规则 |
| `reference/`（可选，本机生成） | 外部资料原文照录：Celeste Wiki（celeste.ink）全部技巧页面，草莓酱训练场（Beginner → Grandmaster）与机制库的全部文本（英文、简体中文），CelesteTAS wiki 里与原版有关的页面（选读，摘要见 `techniques.md` §10），以及在本机导入的社区资料（例如反向钟《Celeste 机制详解》源码解读、岩浆块机制说明，附原 PDF）。索引见 `reference/README.md`；默认正确，数值不一致时以本知识库里对照代码核实的文件为准。原文不入公开仓库，由部署者在本机用 `tools/fetch_reference.py`、`tools/import_reference_pdf.py` 生成（见 `docs/USAGE.md`）；没有生成时 `/kb/reference/` 不存在，各文件里指向它的引用可以忽略 |
| `shared/tools/` | 按工具组织的完整参考：观测、输入与计划、剧情、文件和程序；不要求准备阶段通读 |

## 2. 坐标与单位

- **世界坐标，单位像素**。x 向右为正，**y 向下为正**（向上的速度是负数）。
- 地形网格（`SolidTiles`）每格 8×8 像素。画面 320×180 像素。
- 速度单位 **像素/秒（px/s）**；加速度 px/s²。
- 每帧位移 = 速度 × `dt`；每帧速度变化 = 加速度 × `dt`。
- 角度（瞄准方向）用屏幕坐标：`atan2(y, x)`，因为 y 向下，所以"向上"是 −90°。

## 3. 时间步长

### 3.1 dt 的精确值

- 游戏以固定步长运行，每次逻辑更新的原始时长 `RawDeltaTime` = 固定 166667 tick（1 tick = 100 ns）= **0.0166667 s**，存成 float32 约为 **0.016666699**，比 1/60（0.016666668）**略大**。（推断：来自 FNA 的默认目标帧时长；反编译代码里只看到"取本帧经过时间"，没看到这个值本身被赋值。）
- 游戏逻辑使用 `DeltaTime = RawDeltaTime × TimeRate × TimeRateB × 各 TimeRateModifier 乘积`。正常游玩时这些倍率都是 1，所以 `DeltaTime = 0.0166667`（例外见 3.2 节"7A 撞碎宝石后的残留倍率"）。
- **校验方法**：观测里 `player.internal` 的计时器（秒）每帧减少的量就是 dt；跳跃后 `varJumpTimer` 应依次为 0.2、0.18333…、0.16666…。
- **为什么要精确**：所有计时器都是"每帧减 dt，减到 ≤ 0 为止"，用 float32 运算。dt 取 0.0166667 时，0.15 s 的计时器要减 **9** 次才 ≤ 0；若 dt 恰为 1/60，则要减 10 次。本知识库里所有"多少帧"的数字都按 dt = 0.0166667（float32）算出。下表是常用时长对应的"减到 ≤ 0 所需次数"：

| 时长 (s) | 0.05 | 0.06 | 0.08 | 0.1 | 0.15 | 0.16 | 0.2 | 0.25 | 0.3 | 0.35 | 0.4 | 0.55 | 0.6 | 1.2 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 次数 | 3 | 4 | 5 | 6 | 9 | 10 | 12 | 15 | 18 | 21 | 24 | 33 | 36 | 72 |

（0.06、0.08、0.16 这类不是 dt 整数倍的时长没有边界歧义；0.05、0.1、0.15、0.2 等恰在边界附近，结果依赖 dt 的精确值。）

### 3.2 DeltaTime 与 RawDeltaTime 的分工

| 用 RawDeltaTime（不受时间倍率影响） | 用 DeltaTime（受时间倍率影响） |
| --- | --- |
| freeze frames 计时器 `FreezeTimer` 的递减 | Player 的全部物理、全部计时器 |
| 章节计时、屏幕震动、少数剧情脚本 | 实体（平台、尖刺以外的会动物体）的运动与计时 |
| | 协程（`yield return 秒数`）的等待，除非显式设为用原始时间 |
| | 输入 input buffer 计数器（`VirtualButton` 的缓冲） |

- **TimeRate 变化**：个别剧情会改变 `Engine.TimeRate`（例如序章结尾的慢动作，把 TimeRate 逐帧降到 0）。TimeRate = 0 时 DeltaTime = 0：Player 照常"更新"但什么都不动，input buffer 也不衰减。正常可操作的游玩中 TimeRate = 1。
- **7A 撞碎宝石后的残留倍率**：7A 山顶的宝石（SummitGem，b-02d、c-06c、d-05b、e-01c、f-02b 各一块）撞碎时，`Engine.TimeRate` 先压到 0.5，约 60 帧缓回，最后停在 **1.0083328**，不是 1。这个值一直保留，直到下一次换房（换房开始那一帧的帧末设回 1）、死亡重生或存档退出。任意% 路线不撞宝石，不受影响；全收集类路线在撞碎宝石到出房之间，dt 比平时大约 0.83%，按"减到 ≤ 0 的次数"算帧数时要注意（/sim 实测，2026-12-18）。
- **辅助模式的游戏速度**（Assist Game Speed）通过 TimeRateB 生效；本项目存档按默认 1.0 处理。

### 3.3 Freeze frames（Freeze）

- 某些事件调用"冻结 t 秒"：若当前冻结剩余时间小于 t，就把它设为 t。常见：**冲刺开始 0.05 s**、吃冲刺水晶 0.05 s、冲碎冲刺砖 0.05 s、离开梦境块 0.05 s。0.05 s = **3 帧**。
- 冻结中的每一帧：**输入照常读取并更新**（input buffer 计数照常递减），但关卡里几乎所有实体都**不更新**（Player 不动、计时器不走、平台不动、`Scene.TimeActive` 不增加）。冻结剩余时间每帧减 RawDeltaTime，减到 0 后下一帧恢复正常。
- 桥接工具的帧计数里，freeze frames 也算帧（`{tool:act}` 消耗的帧数包含 freeze frames）。轨迹在 freeze frames 里状态不变。
- 磁带块（CassetteBlock）的节拍在冻结时会被额外推进同样的时长（见 `entities.md`）。

## 4. Madeline 的位置与碰撞箱

- `Position`（整数）是**碰撞箱底边的中点**。观测里的 `pos` = 整数位置 + subpixel 余量。
- 碰撞箱相对 `Position` 的偏移（左、上为负）：

| 名称 | 宽 × 高 | 左上角偏移 | 覆盖范围（相对 Position） | 用途 |
| --- | --- | --- | --- | --- |
| 普通碰撞箱 normalHitbox | 8 × 11 | (−4, −11) | x ∈ [−4, +4)，y ∈ [−11, 0) | 与地形/实心块碰撞、触发器、拾取 |
| 下蹲碰撞箱 duckHitbox | 8 × 6 | (−4, −6) | x ∈ [−4, +4)，y ∈ [−6, 0) | 下蹲时替换普通碰撞箱 |
| 普通受击箱 normalHurtbox | 8 × 9 | (−4, −11) | x ∈ [−4, +4)，y ∈ [−11, −2) | 与危险物/收集品等"PlayerCollider"判定 |
| 下蹲受击箱 duckHurtbox | 8 × 4 | (−4, −6) | x ∈ [−4, +4)，y ∈ [−6, −2) | 下蹲时的受击箱 |
| 羽毛飞行碰撞箱 / 受击箱 | 8 × 8 / 6 × 6 | (−4, −10) / (−3, −9) | — | 仅羽毛状态（序章/1A/2A 未出现羽毛） |

- **受击箱比碰撞箱底部短 2 像素**：脚下最底 2 行像素不参与危险物判定。
- 是否"下蹲"（`Ducking`）就是"当前碰撞箱是不是下蹲碰撞箱"。切换下蹲只换碰撞箱，底边不变。
- 区间都是左闭右开：两个矩形"重叠"要求严格相交（只贴边不算重叠）。

## 5. Subpixel（余量）模型

所有会动的东西（Madeline 这类 Actor，以及平台这类 Platform）都用同一套"整数位置 + 浮点余量"：

1. 每帧要移动的量 `m = 速度 × dt`（float32）加进余量：`rem += m`。
2. 取 `n = 四舍六入五成双(rem)`（.NET 的 `Math.Round`，银行家舍入：0.5 → 0，1.5 → 2，−0.5 → 0，−1.5 → −2）。
3. 若 `n ≠ 0`：`rem -= n`，然后**逐像素**移动 `n` 像素（每步之前检测碰撞，见 `player_physics.md` 的 Monocle 碰撞一节）。
4. 因此余量始终在 [−0.5, 0.5] 内。**撞到东西时余量被清零**。
5. 水平先移动，垂直后移动（Madeline 每帧先 MoveH 再 MoveV）。

观测里的 `internal.position` 与 `internal.remainder` 就是这两部分。

## 6. 一帧里发生的事（全局视角）

每个游戏帧（桥接工具推进一帧）按顺序：

1. 读取输入，更新所有虚拟按键（缓冲计数器在这里递减/重置，见 `input.md`）。
2. 若处于 freeze frames：只做冻结计时，跳过其余步骤。
3. `Scene.BeforeUpdate`：`TimeActive += DeltaTime`；处理上一帧排队的实体增删（被移除的实体、死亡时生成的尸体，都在这一刻才真正离开/加入）。
4. `Level.Update`：若未暂停、未冻结、不在换房过渡中，则按顺序更新所有实体（见下节）。换房过渡期间只有少数实体更新，Madeline 由过渡脚本移动。
5. `AfterUpdate`：执行"帧末回调"。

### 6.1 实体更新顺序 = 按 Depth 从大到小

实体列表按 `Depth` **降序**排序后依次更新：Depth 大的（背景）先更新，Depth 小的（前景）后更新；Depth 相同者大致按加入先后（先加入的先更新，未核实细节）。常见 Depth：

| 实体 | Depth | 相对 Madeline（Depth 0）的更新先后 |
| --- | --- | --- |
| FallingBlock（`behind` 属性为真）、DreamBlock（`below` 属性为真） | 5000 | **先于** Madeline |
| CassetteBlock（未激活时 8990；激活时：Madeline 在其下方为 10，否则 −10） | 8990 / 10 / −10 | 视情况 |
| TouchSwitch | 2000 | 先于 |
| IntroCar | 1 | 先于 |
| **Player（Madeline）** | **0** | — |
| Spikes、BadelineOldsite（初始） | −1 | 后于 |
| JumpthruPlatform | −60 | 后于 |
| Refill | −100 | 后于 |
| Spring | −8501（或附着平台的 Depth+1） | 后于 |
| 普通 Solid（含 FallingBlock 默认、CrumblePlatform 等） | −9000 | 后于 |
| ZipMover | −9999 | 后于 |
| SolidTiles（地形） | −10000 | 后于 |
| IntroCrusher | −10501 | 后于 |
| DreamBlock（默认） | −11000 | 后于 |
| DashBlock | −12999（`blendin` 时 −10501） | 后于 |
| ExitBlock、FakeWall | −13000 | 后于 |

**最重要的推论**：绝大多数移动平台在 Madeline **之后**更新。所以：

- 本帧 Madeline 的状态逻辑读到的"平台给的速度"（LiftSpeed）来自**上一帧**平台的移动；
- 本帧平台的移动会在 Madeline 移动**之后**推/载她；
- 本帧 Madeline 在自己的更新末尾做危险物判定时，用的是危险物**上一帧末**的位置（会动的危险物，例如追逐的 Badeline，存在一帧滞后）。

## 7. 速度换算速查（dt = 0.0166667）

| 量 | 原值 | 每帧 |
| --- | --- | --- |
| 重力 Gravity | 900 px/s² | 速度 +15 px/s（半重力 +7.5） |
| 最大下落 MaxFall | 160 px/s | 2.667 px |
| fastfall 上限 FastMaxFall | 240 px/s | 4.0 px |
| 最大跑速 MaxRun | 90 px/s | 1.5 px |
| 地面加速 RunAccel | 1000 px/s² | 16.667 px/s |
| 空中加速（×0.65） | 650 px/s² | 10.833 px/s |
| 超速减速 RunReduce（地/空） | 400 / 260 px/s² | 6.667 / 4.333 px/s |
| 下蹲摩擦 DuckFriction | 500 px/s² | 8.333 px/s |
| 跳跃初速 JumpSpeed | −105 px/s | −1.75 px |
| 冲刺速度 DashSpeed | 240 px/s | 4.0 px（对角每轴 2.828 px） |
| 冲刺结束速度 EndDashSpeed | 160 px/s | 2.667 px |
| 攀爬上/下/滑 | −45 / 80 / 30 px/s | −0.75 / 1.333 / 0.5 px |
| walljump 水平 WallJumpHSpeed | 130 px/s | 2.167 px |
| 体力：向上爬 / 静止抓墙 | 45.4545 / 10 每秒 | 0.7576 / 0.1667 每帧 |

## 8. 如何用本知识库搭一个逐帧模拟器（建议阅读顺序）

1. **本文件 §3–§6**：dt、freeze frames、subpixel、实体更新顺序。
2. **`input.md`**：每帧输入如何变成 `MoveX`、`MoveY`、瞄准方向、`Jump.Pressed` 等；尤其是 input buffer 5 帧、松键清缓冲、冲刺方向在冻结结束后才读取。
3. **`player_physics.md` §3（每帧更新顺序）**：这是模拟器主循环的骨架，必须逐条照抄顺序。
4. **`player_physics.md` §5（StNormal）+ §6（碰撞回调与修正）+ §14（Monocle 碰撞与平台运动）**：跑、跳、重力、墙、碰撞。先只实现这几部分，用"原地跳""助跑跳""走下平台"的轨迹和游戏对比。
5. **`player_physics.md` §7（liftboost）+ §8（StDash）**：冲刺时间线（受理帧 → 3 帧冻结 → 10 帧 240 速 → 结束），super / hyper / walljump。
6. **`player_physics.md` §9（StClimb）**、§10（StDreamDash，2A 需要）、§12（弹簧等实体给的速度）、§13（死亡、边界、换房）。
7. **`entities.md`**：只实现当前房间里出现的实体类型。
8. **校验**：把观测里的 `player.internal` 作为初始状态，喂入与 `{tool:act}` 相同的输入，对比 `last_act.json` 的逐帧轨迹（位置、速度、状态）。轨迹第 j 行是"用第 j 帧输入更新完之后"的状态。先做到一致，再做路径搜索。

## 9. 全局"未核实/推断"清单

- dt = 0.0166667 的来源（FNA 默认帧时长）为推断，但可用观测数据直接验证。
- 同 Depth 实体之间的更新先后细节未核实。
- 冲碎冲刺砖触发的冻结在"下一帧开始时"才登记（因此比冲刺的冻结晚一帧开始），由代码结构推断。
- 追逐的 Badeline 精确滞后帧数（约 93 帧）受浮点累积影响，未核实。
- 其余条目见各文件内的标注。
