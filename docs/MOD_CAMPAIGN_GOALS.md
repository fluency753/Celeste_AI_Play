# Mod campaign 目标与地图放行

## 任务、地图身份与游戏进度

试玩任务分别记录起点、地图放行范围与验收条件。地图身份使用游戏实际载入的 SID 和原生 mode。显示名、菜单面别和入口是目录信息，可以指向不同于面板所属地图的实际身份。官图的 7A 等简称继续作为输入和交流别名。已加载但未解锁的地图可以加入目标。游戏管理解锁，任务只管理玩家可以进入的范围和如何验收。

Bridge 从已加载的 Everest 地图导出目录。常规 campaign 可按原生 LevelSet 组织；Collab Utils 2 存在时通过其公开运行时接口提供 collab、lobby、关联地图和 Heart Side。分组关系与地图之间的入口是两种不同的事实。Alt Sides Helper 的面板入口、面别标签和重定向目标以该 Mod 实际提供的信息为准；未经核实的入口方式保持未知。Pist 和静态地图扫描仅作为设计与诊断参考。

在控制台的「运行时地图任务」启用此功能。选好已有存档，点「读取游戏地图」，再选择实际地图与验收条件、按顺序追加目标。跨图任务分别选起点和放行范围。目录由指定游戏进程导出，开始试玩时主控会重新核对地图身份。游戏必须完成内容加载，提供读目录的按钮只在主控未持有连接时可用。

命令行用 `--map-task` 传入同一份 JSON，连同 `--save`、`--save-slot` 使用。空闲的测试实例可用 `python -X utf8 tools/dump_campaign_catalog.py --port <桥接端口>` 导出原生地图目录。先把游戏停在选档／选关，或者留在目标范围内的当前存档；主控只载入指定存档，由 Player 决定菜单、剧情与跨图路线。

```json
{
  "start": {"sid": "0-Lobby/TempleTrials", "mode": 0},
  "campaign": {"kind": "collab", "id": "Ascensia"},
  "goals": [
    {"kind": "enter", "map": {"sid": "Ascensia/manyMaps/pools/pools", "mode": 0}}
  ]
}
```

`start` 可省略。设置 `campaign` 需要明确定义起点。按 `collab` 选择游戏公布的 collab ID，按 `level_set` 选择一个完整 LevelSet，或用 `level_set_tree` 选择前缀下实际加载的 LevelSet（例如 `Ascensia`）。`allow` 可预先授权具体 SID 和 mode。地图计划按配置中的顺序执行。目标类型为 `enter`、`room`、`clear`、`lobby`。房间目标填写实际 `room`。只验收 7A 时，把 `include_epilogue` 设为 `false`。


## 默认放行范围

| 目标 | 放行范围 | 验收 |
| --- | --- | --- |
| Lobby 内明确可达的一张地图或一个面 | 目标与进出需要的 lobby。其他投稿图在确认入场时拦截。 | 指定地图及面在本次试玩实际通关。 |
| 顺序通关同一 lobby 内的地图 | 当前目标与进出需要的 lobby，完成当前目标后才切换到下一项。 | 按用户指定顺序核验完成事件。 |
| 指定 Heart Side | 所属 lobby 及其成员。Player 自行决定如何找到入口或解锁。 | Heart Side 实际通关。 |
| 完成整个 lobby | 所属 lobby 及其成员，包括所属 Heart Side。 | Mod 明确的 lobby 完成信号，或经确认的指定水晶之心或 Heart Side 完成规则。证据不足时显示无法自动核验。 |
| 从指定入口寻找跨图终点 | 用户选定的 campaign 或显式地图范围。允许范围内的分叉、回环和重访。 | 本次从指定入口出发后，实际触发用户指定的终点事件。 |

明确可达投稿图走默认窄范围。Heart Side 和 lobby 目标使用它们所属 lobby 的运行时分组，Player 自行判断如何找入口和开门。本 lobby 内按默认范围游玩时不用申请。需要跨出范围时，Player 调用 `request_map_entry` 提交一个具体地图和理由。用户通过控制台批准或拒绝，批准覆盖该地图及运行时核对到的返回 lobby，有效期为当前目标。配置里的 `allow` 是整次试玩的预授权。

放行核对在游戏解析出实际目的地之后、可拦截的原生确认或入场之前进行。按存档槽、SID 与面核对手动入场；已授权的自动剧情与返回路径在自己的阶段继续执行。客户端无法在入场前接管某条 Mod 跳转时，只能按实际观测报告越界并暂停，不能宣称已拦截。不能根据任意包路径或静态连线把不属于该 lobby 的地图加入名单。

## 完成事件与续跑

支持当前尝试中的地图入场、房间到达、地图通关以及有可靠身份的收集物或 Mod 完成事件。目标定义与实际事件分别保存。恢复续跑时用已提交事件和当前观测接续；面板预选项、旧存档成绩、Player 自述均不能替本次事件验收。无法核实结束机制的地图仍可设入场或房间目标。Collab Utils 2 1.13.6 的运行时适配识别其 Heart Side 通关同时登记 lobby 通关的规则。其他版本仍可用原生 lobby 通关事件，或者配置经核验的 `"proof": {"kind": "clear", "map": …}`（指定 Heart Side）或 `"proof": {"kind": "heart", "map": …}`（lobby 自身水晶心）。一个 Heart Side 通关可以同时满足顺序表中相邻的 Heart Side 和 lobby 目标，实际事件只记一次。Lobby 归属关系本身不足以证明完成。

常见回归场景包括官图 7A 通关后自然进入尾声、直接指定某张 Collab 投稿图、需要或不需要开门的 Heart Side、由指定水晶之心或 Heart Side 完成的 lobby、Alt Sides 落到其他实际 SID、无结算的地图和动态跨图分支。选择 7A 时默认包含尾声，明确取消后只核验 7A。游戏触发的剧情跳转照常继续。

TempleTrials 的用例从 Ascensia 的选关入口进入，以实际进入 The Bottom 为终点。选关入口 `0-Lobby/TempleTrials` 在 `Ascensia/` 之外，试玩范围由显式入口与选定 campaign 共同定义。普通池塘与红池塘的静态面板目的地相同，入口位置及可达性随 Gateway、八颗水晶和剧情旗标变化。这些游戏进度无需写入任务，也无需主控预构建跳转图。进入普通池塘、显示 The Bottom 面板和实际载入 The Bottom 必须有不同的验收结果。

## 运行记录与兼容范围

`campaign_catalog.json` 保存开跑时的实际目录，`map_task.json` 记录当前目标、来自 Bridge 的通关与水晶心事实及授权决定。继续原运行时保持任务和槽位，Bridge 热重载保留事件代次与尚未确认的事件。主控先保存再确认事件，重复观测不重复验收。同一事件完成最后的通关目标后，在原生结算返回菜单或可操作地图时收尾。

标准面板、存档继续与 `LevelEnter.Go` 都可在原生入口前检查。Collab Utils 2 1.13.6 的返回 lobby 菜单额外检查它当下指定的返回位置。Alt Sides Helper 通过实际加载的面板元数据提供别名，最终仍根据解析的 SID 和 mode 放行。直接切换场景的自定义 Mod 可能先执行自身副作用，Bridge 在发现实际地图越界后停止后续输入。此机制不推断 Mod 的心门、房间可达性及最终是否有通关触发器。
