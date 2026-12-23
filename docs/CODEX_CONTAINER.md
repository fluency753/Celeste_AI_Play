# Codex 容器执行

Codex App Server 与原生 Shell、补丁编辑工具均运行在智能体容器内。宿主主控通过 `docker exec -i` 的标准输入输出管理模型会话，游戏操作仍进入同一主控实现，不开放桥接端口、宿主文件系统或 Docker socket。新建、准备、聊天、取名、恢复和模型列表查询均使用容器设施；旧宿主会话维护脚本只用于迁移前记录。

模型 API 的可重试断连由 CLI 自动重连。主控收到属于当前会话／回合的明确网络错误后，网页 HUD、控制台及游戏内 HUD 显示“模型连接中断，等待重试”，并停止累计思考时间。仅以同回合的新模型文本／推理增量或递增 token 用量结束等待，本地 Shell 输出、工具完成及重复用量不能证明网络已恢复。运行时没有普通的重连成功通知，因此结束点表示“再次观测到模型进展”；首次报错之前的空窗不推测为断网。此状态不清空工具、不取消回合、不改变游戏输入，真实工具仍正常计量，执行器内部重试的现实预算口径保持原状。

`metrics.json` 的 `network_retrying`、`network_retry_since_wall`（Unix 秒）、`network_retry_reason` 标识当前重试，`network_retry_s`（秒）和 `network_retry_episodes` 为累计值。HUD 快照的 `status=net_wait` 只表示显示状态，`activity_status` 保留原活动状态供工具计时；用户暂停和结束优先。`decision_timing.jsonl` 记录 `network_retry_started/ended`，结束的 `outcome` 区分模型重新产出、回合结束和暂停。已有正式网络暂停的 `net_wait_s` 口径不变；旧数据缺少新字段时留空，不追溯修改历史统计。Claude 的短暂自动重试也使用相同计量，但其正式网络等待仍追溯首错，可能与 `network_retry_s` 重叠，不能相加。续跑只恢复累计值，重新确认连接状态。

原生工具门禁或完成回执异常写入会话专属持久卷中的 `/home/agent/.codex/diagnostics/codex-hook-errors.jsonl`（即 `$CODEX_HOME/diagnostics/codex-hook-errors.jsonl`）。字段包含 `wall`（Unix 秒）、`elapsed_s`（本次 hook 的现实耗时）、`stage`（`input/configuration/request/response_json/decision`）、`hook_event_name`、`session_id`、`turn_id`、`tool_use_id`、`tool_name`；异常包含 `exception_type/message/traceback`，完成回执被拒绝时包含 `decision/reason`，未提供的关联字段为 null。保留异常链，不保存工具参数、命令、返回正文或认证 token；错误文本中的本次门禁 token 脱敏。日志写入失败会在 stderr 报告，并继续返回原有的 Pre 拒绝或 Post“操作已执行、回执未确认”说明。stderr 可能被 CLI 捕获，不保证进入宿主的 `codex_stderr.log`。

原生工具的 Post 回执丢失或迟到时，主控以同一调用的 `item/completed`（`commandExecution`／`fileChange`／`imageView`，`id` 即钩子的 `tool_use_id`）结束计时并放行规划回放，不再等到回合收尾；工具历史记 `completed_by_event`，迟到的回执不重复记账。动态游戏请求带请求票据：主控在所有等待（动作锁、规划回放、思考展示）之后、第一次游戏输入之前核验发起轮次仍有效，轮次已结束、已换到新轮次、用户暂停或停止、模型断线后重新生成（`error.willRetry`）时，旧请求不执行、不显示思考；已开始输入的请求保留已执行范围，不重试。

App Server 本身（容器里的 `docker exec` 进程）的输出流意外结束时，主控先等它最多 3 秒拿到退出码，再读本次 App Server 写进 `codex-control/codex_stderr.log` 的最后几行（同一文件里更早的 App Server 输出不算），用 `docker inspect` 记下容器状态（状态、退出码、OOM、启动时间），追加到 `codex-control/app_server_exits.jsonl`，并写进报错与运行目录的 `controller.log`。退出码为空表示进程仍在运行、只是输出流断开；容器状态读取失败（例如 Docker 本身不可用）时记下失败原因。主控自己关闭 App Server 时不记。

可在不调用门禁、不恢复游戏的情况下，用 `docker cp <容器名>:/home/agent/.codex/diagnostics/codex-hook-errors.jsonl <本机目标路径>` 提取；没有失败记录时文件可以不存在。该文件不在共享登录卷内，当前不会自动附入会话导出包。更新此 hook 需要重新构建智能体镜像，已运行容器不会仅因源码更新而改变。上游模型 API 断连与 hook 到本机 `/gate` 的 HTTP 失败属于不同通道，排查时应结合各自日志，不能根据上游断连直接归因本机回执失败。

## 安装与账号

```powershell
docker build -t celeste-agent:0.1 agent-container
```

镜像固定 Codex CLI 0.169.0，与主控的版本核验保持一致。模型目录以账号实时返回为准，登录过期时需重新授权，升级客户端不能代替授权。更新该固定版本后须重建镜像；模型目录账号容器和目标工作区在下次使用时按既有流程重建，持久卷保留，在运行的其他容器不会自动更新。首次准备或试玩创建工作区后，使用提示里的容器名称登录，按输出在浏览器完成授权。

```powershell
.\.venv\Scripts\python.exe -m orchestrator.codex_container --container '<容器名>' login
.\.venv\Scripts\python.exe -m orchestrator.codex_container --container '<容器名>' status
```

HUD 新建的 Codex player 会话各自持有工作区、线程和配置。登录单独保存在项目的 `celeste-player-codex-auth-v1` 持久卷，默认在这些新工作区间串行复用。命令行可用 `--codex-player-login` 选择同一身份。既有独立工作区继续在自己的卷维护凭据，测试可使用独立工作区。设备登录和 App Server 在共享卷上持有同一把独占锁，App Server 退出后下一个工作区才能接力，由持有者原生续期。

首次创建 Player 的 Codex 工作区卷时，主控从本机 `$CODEX_HOME/config.toml`（默认 `~/.codex/config.toml`）复制已配置的 `model_context_window` 和 `model_auto_compact_token_limit`，生成该工作区自己的 `/home/agent/.codex/config.toml`。宿主文件缺失或没有这两项时使用 Codex 默认值；文件读不了、格式有误或某项不是正整数时，主控输出提示并跳过该项（读不了则两项都跳过），照常创建工作区。现有卷沿用其配置，复用、重启或重建容器时不会同步桌面改动；已启动的工作区可以单独配置。模型目录账号容器使用自己的配置。其他宿主设置及登录凭据走各自的入口。

首次准备或试玩发现缺少登录时会输出 `--container NAME login` 命令。授权完成后，命令行重试原命令，HUD 点击「登录后重试准备」继续使用同一工作区。登录正被其他工作区占用时先退出聊天或挂起试玩。模型列表使用独立账号容器的目录接口，可在无登录状态下读取目录，目录结果只用于选型。

主控每次启动所管理的 Codex Player 时，先通过 App Server 的 `account/read`（`refreshToken: true`）请求本次 Player 的登录令牌续期。开始或续跑正式试玩时，这一步在接管游戏和启动 OBS 之前的开局预检内执行，接下来的实际 Player 复用已验证的登录。准备、独立聊天和取名使用各自启动的 App Server 发出同一请求。令牌仍由 Codex 原生读取和保存；账号读取成功并不保证 OAuth 换发成功，正式试玩仍以所选模型的预检轮次确认访问。若明确需要重新授权，按原工作区登录提示处理。

开局预检使用标准服务档位，原试玩线程和游戏工具不参与。试玩期间，若 Codex 自身刷新后仍报告明确的鉴权错误，主控等已受理的游戏调用完成，保留游戏接管和录像，并在 HUD 和运行摘要提示要授权的容器。重新授权后，使用原目录 `--resume`，核对上次动作和当前观测再继续。普通网络故障沿用原有退避，App Server 断开仍由手动续跑接回。

账号卷和工作区 Codex 卷均不入库，工作区程序无法读取凭据或访问网络。共享 player 登录使用专门的设备授权，不复制桌面登录缓存。

官方支持 [设备登录及向 Docker 复制登录缓存](https://learn.chatgpt.com/docs/auth#login-on-headless-devices)。这里使用 ChatGPT 订阅认证，不要求改用 API 计费。

## 与 Claude 共用的部分

- 容器创建、复用、重建、工作区与知识库挂载、CPU 限额沿用 `container.ensure_container`。
- 原生 Shell、补丁与图像读取钩子进入同一 `/gate`，共用 `tool_gate.decide_tool` 的工作区许可，检查请求归属，不受游戏阶段和规划额度限制；游戏工具沿用 `SessionControls` 的暂停／目标守卫与同一业务实现；预置模拟额度仅由主控模拟入口核验，不再装配旧工具规划门禁。两边门禁失联或请求无效时均拒绝本次调用。
- 时长上限都由 `agent.bash_limits_ms` 决定：未写 `timeout_ms` 时用默认值（速通模式 `bash_default_s`），写了则不超过最大值，与 Claude 的 Bash 相同；恢复、目标、游戏操作、录制和房间业务共用已有主控。
- 原生 Shell 用 `/bin/bash -c` 执行，`set -euo pipefail`、`source`、`[[ ... ]]` 与 Claude 的 Bash 一致；主控自动重试程序沿用原来的 `/bin/sh`。
- 所有阶段均保留工作区读写和程序能力，`apply_patch` 可修改 `/workspace`，原生 Shell 可运行程序；仅游戏通道按试玩状态开关。
- 普通程序的网络、可写范围和凭据隔离边界保持一致。Codex Shell 包装与主控自动重试程序使用同一份 `agent-container/program_sandbox.py`；Claude 内置 Bash 仍由 Claude 的 sandbox-runtime 实现隔离。

工作区根目录支持普通 `git init`、`git add` 和 `git commit`。`celeste-write` 显式开放 `/workspace/.git`，该路径同时绑定到宿主工作区里的真实 `.git` 目录；Git 数据仍随工作区保存。子挂载点不能被 agent 改名或替换为外指链接，`.git` 内部的链接也不获得工作区外写权限。容器镜像的 root 所有系统配置仅信任 `/workspace`，处理 Windows 挂载所有权显示不一致的问题，不使用 `safe.directory=*`。网络、凭据、其他受保护目录及 `celeste-read` 权限保持原规则；`approval_policy=never` 不代替文件权限。

启动时若根 `.git` 已是符号链接、Windows 目录联接或文件式 gitdir，会在替换旧容器前明确拒绝，不删除或转换已有仓库。重建保留工作区和会话数据卷，并把 `/tmp` 的文件按归档属主和权限恢复。Codex 的进程 socket 目录和临时挂载锁由新进程创建。用户此前自行建立的 `.celeste-git` 等仓库不会自动迁移；没有根 `.git` 时只创建挂载用的空目录，是否初始化仓库由 agent 的任务决定。

Codex 钩子负责原生工具格式、会话／轮次身份、执行前后计量、可靠超时和进程收尾。托管权限及钩子文件归 root，原生程序不能修改。工作区固定标为 untrusted，不加载 agent 可写的项目配置、MCP 或项目钩子，与 Claude 的 restricted 入口对齐。Shell 采用非登录执行；固定版本 CLI 实测将自定义 shell 路径规整为可信解释器，钩子的归一化参数不含原始 shell 字段，不能将此说成钩子拒绝了该字段。升级 CLI 必须复验该边界。内层程序得到稳定 PATH 与临时 HOME；外层 HOME 不设为程序可写目录。App Server 使用独立 owner 标识，关闭时按 PID、启动时间和 UID 核验自身进程树，不用 `killall`，不影响同容器其他进程。

## 保留的差异

| 项目 | Claude Code | Codex |
| --- | --- | --- |
| agent 循环与压缩 | Claude Code 管理 | App Server 管理 |
| 原生编程工具 | Bash、Read、Write、Edit、Glob、Grep | Codex 原生 Shell、补丁，以及主控登记的 `read`／`glob`／`grep` |
| 工具协议 | MCP 与 Claude 钩子 | App Server 事件、动态游戏工具与 Codex 钩子 |
| 图像交付 | 工具结果图像 | 将游戏图像送入同轮原生 image 通道，工具文字不序列化图像 |
| 知识库阅读核验 | Claude Read 结果中的完整行 | 必须使用 read；完整行正文经同轮 steer 投递，Codex 把它记入历史后，用相同行元数据计量 |
| 规划轮次分组 | 同一 assistant 消息内工具归为一组 | 当前协议按工具调用归组；不能用整个 turn 冒充一条消息而少计 |
| 普通文件查询 | Read／Glob／Grep 不属于 Bash | read／glob／grep 走共享 Read／Glob／Grep 门禁，不算程序；原生 Shell（包括 cat、ls、grep）遵守沙箱与单次时限，不占游玩规划次数 |
| 订阅认证 | Claude 登录方式 | Codex 设备登录与独立缓存，刷新机制不同 |

这些是协议或产品设施差异，不据此维护不同的游戏规则。新会话登记 `read`、`glob`、`grep`，原生 Shell 和补丁工具继续负责编程；旧 `celeste_bash/write` 返回停用说明，不执行。两边通过 Bash 读取都不计入 KB 阅读进度。聊天、暂停和试玩结束后，这三个工具与原生 Shell 均可用，不受游戏阶段或规划额度限制。

笔记提醒与直播解说提醒只放进模型确定会收到的地方：动态工具（含读取失败、投递失败和异常）的结果、新一轮的输入，或原生工具执行时经同轮 steer 投递并在 Codex 记入历史后才确认。原生工具钩子的 `additionalContext` 不再承载提醒；轮次中断导致投递丢弃时，提醒保持待发，直播计时放回。

## read

必读知识库必须显式使用 `read`。接口以 `file_path` 指定文件或目录，兼容旧参数 `path`（同时提供时必须一致）。例如：

```json
{"file_path":"/kb/README.md","offset":1,"limit":200}
```

- 文本：`offset` 从第 1 行开始，`limit` 为行数，默认 2000 行。返回行号、完整行范围和总行数；分页或字符预算截断时明确给出续读位置。空文件、超出文件末尾和超长单行都有说明。仅完整行计入 KB，片段不计；当前仓库 KB 的最长行低于单行预算。行边界与主控统计总行数一致（Python `splitlines()`）；行内其余控制字符（如 ESC、BEL）显示为 `\x1b` 这类转义，整行照常计数，不再整份拒读。含 NUL 的文件按二进制处理。
- 目录：按名称列出目录项及类型、大小，`offset/limit` 按目录项分页；符号链接只标注、不跟随。
- 图片：支持 PNG、JPEG、GIF、WebP，作为模型可见图像交付，最长边缩至 1280 像素。动画只显示首帧，透明背景合成为白色。
- PDF：提取文字并渲染页面图像，`pages` 使用 `"1-5"` 或 `"1-5,8"`，最多 20 页；省略时读取前 5 页。需要重新构建包含 Poppler 的镜像。
- Notebook：展示单元源码、文本与支持的图像输出；此时 `offset/limit` 按单元分页，不执行其中的代码。

输出预算是本项目的明确限制，并非逐字复刻 Claude Code 的 token/文件大小上限：单文件最多 32 MiB，单次文本最多 100000 字符，单张处理后图片最多 1 MiB，多图合计最多 4 MiB／20 张。预算不足会告知未返回范围；不把未返回部分算已读。

读取仅限 `/workspace`、`/kb`，采用只读、零网络沙箱，不开放宿主路径、登录卷或凭据。拒绝符号链接、硬链接和特殊文件，避免绕过文件权限或路径竞态；这些安全边界比 Claude 通用文件接口更窄。普通文本支持 UTF-8/BOM、带 BOM 的 UTF-16；不支持的编码和二进制格式明确报错，可在获准的 Bash 中使用相应格式工具处理。

所有读取与搜索结果（不只 KB）的正文和图像都经原轮次 `turn/steer` 交付。Agent 只接收工具来源、一份规范路径、必要的行范围、正文与截断／错误／续读提示；工具返回仅短确认，不重复路径、进度与正文，也不把图片序列化为编码文本。固定版本 CLI 实测：动态工具文本会按模型截断策略缩短（9.6 万字符只保留约 1.2–5 万，中段省略），steer 的用户输入原样保留，因此正文及必要警告不能只放在工具返回里。

`clientUserMessageId` 仍随协议发送，但长调用 ID、回执 ID、完整文件元数据和投递状态不再进入 Agent 正文，记录在运行目录的 `tool_deliveries.jsonl`。日志区分发送、排队、历史接收、送达未确认与丢弃，不记录图片 Base64 或思考内容；日志写入失败不会隐去已执行的游戏动作。游戏图片说明保留类型、帧号和房间等核对信息，长调用 ID 仅留日志。

`turn/steer` 的确认只表示输入已排队：固定版本实测在下一次模型请求前中断轮次时，排队输入被丢弃且不会出现在后续请求中。所以 KB 行只在 Codex 把这条输入记入历史（发出 `clientId` 等于回执编号的 `userMessage` 事件，或已确认排队的轮次正常完成）后才计量。缺少 `clientId` 的兼容事件按同一线程／轮次、完整输入文本及图片顺序／数量的指纹关联，按消息 ID 去重，同正文并发读取逐条确认；不再搜正文里的回执字符串，也不接受 assistant 回显或部分正文。轮次中断、失败时尚未送达的页不计量，超时后仍允许实际历史接收事件证明送达；重试读取不隐式执行或重做游戏动作。即使 code-mode 不打印工具返回，正文也不会被隐藏。已移除原生 Shell 的原文匹配、raw 回执和 rollout 尾读计量，只有这一个 KB 读取入口。

## glob 与 grep

与 Claude 的 Glob／Grep 对应，同一只读工作器、同样的根目录和逐级不跟随符号链接的遍历；不运行程序，不受模拟预算限制，不计入 KB 阅读进度。

- `glob`：`pattern` 支持 `*`、`?`、`**`、`[...]`、`{a,b}`，相对 `path`（默认 `/workspace`）匹配完整相对路径；以 `/` 开头的模式自带起始目录。结果按修改时间从新到旧，`offset/limit` 分页（默认 250 条）。
- `grep`：`pattern` 为 Python 正则，`path` 为文件或目录，`glob` 过滤文件名（不含 `/` 时只比较文件名），`output_mode` 为 `files_with_matches`（默认）、`content`（带行号，可加 `context` 行上下文）或 `count`，`ignore_case` 忽略大小写。跳过二进制、硬链接和超过 8 MiB 的文件；遍历超过 10 万项或读取超过 256 MiB 时停止并说明结果可能不完整。

## 旧会话迁移

先停止该会话的主控，再在其容器中显式导入原 rollout：

```powershell
.\.venv\Scripts\python.exe -m orchestrator.codex_container --container NAME import-session --file <原会话.jsonl>
```

只导入该份会话记录，不复制宿主配置或其他会话。导入保留原文件，目标已存在时拒绝覆盖。之后按原运行目录恢复，继续同一会话 ID 和工作区；不存在或游戏工具登记不完整时明确报错；文件工具按下面的兼容规则处理，不另建会话、不回落宿主执行。旧 `--runtime host` 对 Codex 规范为 container；host Claude 的既有含义不变。

动态工具登记随原会话持久化，固定版本协议的 `thread/resume` 也没有 `dynamicTools` 字段，新增接口不会在恢复时补入。新会话只登记无前缀的 `read/glob/grep`；旧会话的 `celeste_read/celeste_glob/celeste_grep` 保留兼容，进入同一后端和门禁，不双登记或重复计量。恢复时按每个工具实际登记选择名称（同时存在时优先无前缀名），首条消息给出旧名映射，KB 提醒与重试建议也使用实际登记名；不会改写文件原文中的工具名称。缺少 `read`／`glob`／`grep` 的旧会话仍可恢复：主控记录日志，并在恢复后的第一条消息里说明哪些工具不可用；只有还要按行核验必读知识库（准备未完成）却没有 `read` 时才拒绝，须新建准备会话。具有旧 `path/offset/limit` 登记的会话可继续兼容读取（含目录列表），但新增 PDF `pages` 参数和搜索工具需要使用新建会话的完整登记。

容器会话在运行状态里记录 `session_storage=container`，不再用宿主归档目录推断其状态。容器会话也不因宿主存在同 ID 的归档副本而从 HUD 隐藏。

11-03 以前建立的容器会话若开着模拟辅助、`celeste_simulate` 缺少 `request_id`，恢复时会明确拒绝；请新建准备会话，或关闭模拟辅助后再恢复。

## 验证边界

回归使用隔离的模型／Docker边界；真实验收使用独立工作区与专用登录卷，不连接用户游戏、OBS 或在用主控。应分别检查原生创建与增量编辑、程序反馈、同会话恢复、门禁拒绝、超时、中断及容器进程清理、图像接收。不能以工具最终成功代替正常路径成功：模型重试绕过缺 PATH、登录 Shell 差异等失败，也必须修复并重验。

进程归属的独立验收：`python -m calibration.codex_container_ownership_check`，仅操作临时专用容器，结束后清理。长期 OAuth 刷新、完整真实关卡试玩和真实上下文压缩不属于本轮短验收覆盖范围。

Git 文件权限可用显式隔离回归检查：先构建待测镜像，再设置 `CELESTE_CODEX_GIT_IMAGE=<镜像标签>` 并运行 `python tools/run_tests.py calibration.codex_git_permissions_test -v`。它只创建临时工作区和专用容器，不挂账号卷、不连接模型或游戏；通过镜像内固定版本 Codex 原生沙箱及生产 Shell 包装验证初始化、跨进程提交、只读档位和越界拒绝。未设置变量时跳过，不在普通回归中自动访问 Docker。真实模型接收、原生工具钩子与同会话跨轮次验证另行执行。

### 共享 player 登录专项回归

在仓库根目录用 PowerShell 构建专用测试镜像。构建成功后，在同一个终端指定该镜像并运行测试。

```powershell
docker build -t celeste-agent:codex-login-test agent-container
```

```powershell
$env:CELESTE_CODEX_PLAYER_LOGIN_TEST_IMAGE = 'celeste-agent:codex-login-test'
.\.venv\Scripts\python.exe -X utf8 -m unittest calibration.codex_player_login_test -v
Remove-Item Env:CELESTE_CODEX_PLAYER_LOGIN_TEST_IMAGE
```

看到 `Ran 1 test` 和 `OK` 即通过。未设置镜像变量时，普通回归会跳过该用例。用例使用随机命名的临时 Docker 容器和登录卷、关闭网络并写入假凭据，结束后清理容器和卷。它验证真实 App Server 的 A → B → A 登录接力、并发启动和登录写入拒绝，以及沙箱无法从工作区链接或共享卷路径读出凭据。可以在正式试玩期间运行，真实账号 OAuth 续期和 Celeste 实机换局另行验收。

### 真实模型冒烟

选一个固定的测试工作区标签和空闲的 MCP 端口。通过命令行准备测试工作区，沿用其独立登录卷，并串行运行需要真实模型的测试。首次提示缺少登录时，按输出对测试容器做一次设备授权，再重试原命令。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m orchestrator.preparation --engine codex --agent dev-codex-example --knowledge explore --mcp-port 47831 --hud-managed --quick-check
```

将示例标签和端口换成测试环境实际使用的值，启动时省略 `--codex-player-login`。冒烟验证模型访问和知识库索引读取，不连接游戏或 OBS，结果写在运行目录的 `prepare_summary.json`。要验证实际游戏动作，再单独安排实机测试并指定测试存档槽。
