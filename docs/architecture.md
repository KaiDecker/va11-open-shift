# OPEN SHIFT 架构

## 运行边界

OPEN SHIFT 由三部分组成：

- GameMaker 补丁：复用原版房间、文本框、调酒器、音乐选择和存档页面；
- 本地 Python bridge：负责认证回环 HTTP、场景队列、调酒结算、存档配对和诊断；
- SQLite 世界库：保存角色状态、事件、剧情游标、每日流程和配对存档。

在线模型只提出受限的行动、世界事件或对白草稿。规则层验证并提交结果，模型不能直接修改
现金、关系、时间、存档或剧情游标。安装器使用当前 Windows 用户的 DPAPI 保存 API Key。便携包只在当前会话使用密钥。

玩家可以在启动器选择两种体验：`local` 本地无 API 模式只生成确定性的口味点单和简短出杯反馈，
不读取 API Key，也不发起 provider 请求；`agent` 模式支持动态事件、记忆和对白。两种模式
共用调酒、收入、存档和跨日规则，但使用不同的每日故事图版本，切换模式不会复用另一模式的对白缓存。

### Agent 在哪里做决定

| 入口 | 谁决定下一步 | 记忆如何参与 |
| --- | --- | --- |
| 游戏营业日 | `cli.py` 启用 `daily_story_mode`。`story_sources.py` 选顾客，`order_service.py` 和 `drinks.py` 确定订单，出杯结果选择剧情分支。 | 在线模式为角色对白检索记忆，也可请求城市新闻候选。本地模式使用预写对白。 |
| 打烊后 | `SimulationEngine.advance_shift()` 使用本地策略让五名角色行动一天。`RuleEngine` 处理工作、休息、联系、邀约与承诺。 | 行动更新关系和记忆。下次开门时，顾客的状态和最近两笔点单会影响回访。 |
| 独立模拟 | `SimulationEngine.run_until()` 运行相同的行动循环，额外生成世界报告。 | 可传入决策策略，默认使用确定性的 `LocalPolicy`。`MockProvider` 仍是可用的兼容名称。 |

`shift_flow.py` 把收入、营业日、世界时钟和角色行动放在同一笔事务里。正常确认结算和重开游戏时
补结算共用这条路径。行动使用存档的世界种子，事务内不请求模型。重试已完成的结算不会重复执行行动。
营业收入只计入玩家实际出杯的款项，角色在模拟中的消费独立记账。

旧版存档可能只推进了时钟。营业结算时，逾期的周期行动按原有间隔对齐到当前时刻或之后的第一个时段，
过期的邀约和承诺则各自保留，在当前时刻处理。独立模拟保留严格的时钟检查，拒绝回退时不会丢掉队首。
调试模拟请使用单独的世界库，避免改变正在游玩的存档。

这里参考了 [APScheduler 处理错过的定时任务](https://apscheduler.readthedocs.io/en/latest/userguide.html#missed-job-executions-and-coalescing)
和 [Mesa 分阶段执行角色行动](https://mesa.readthedocs.io/stable/overview.html#agent-activation-patterns) 的设计。
本项目按游戏时钟推进，继续使用已有的 SQLite 队列和规则引擎，不需要安装额外的调度服务或运行库。

### 模型服务

- `provider_profiles.py` 负责便携包的服务选择，在当前用户目录保存地址、模型、协议和输出格式。它只在确认目标为 DeepSeek 官方 HTTPS 地址时复用旧的环境变量。其他地址单独提示输入密钥。游戏进程不会继承 bridge 的密钥变量。
- `runtime_config.py` 负责校验 TOML。`cli.py` 复用同一套参数转发逻辑，支持 `launch --config`、`serve-bridge` 和单次探测。命令行模式可用 `api_key_env` 指定自己的密钥环境变量。便携菜单限定使用会话变量。
- `provider_api.py` 处理地址、鉴权、请求格式和响应提取。支持 [Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)、[Responses](https://developers.openai.com/api/reference/resources/responses/methods/create) 和 [Claude Messages](https://platform.claude.com/docs/en/api/messages/create)。[DeepSeek](https://api-docs.deepseek.com/) 和 [Gemini](https://ai.google.dev/gemini-api/docs/openai) 预设共用 Chat Completions。远端使用 HTTPS，本机回环可用 HTTP。拒绝重定向和含凭据、查询参数、片段的地址。
- `byok.py` 负责游戏输入、调用预算、对白重试和结果校验。四类任务复用请求构造逻辑。中转站可用 `prompt_only` 省略格式参数，返回值仍要通过规则校验。Messages 默认通过提示要求 JSON，自定义 `json_schema` 时使用 [结构化输出](https://platform.claude.com/docs/en/build-with-claude/structured-outputs)。

TOML 可省略 `protocol`，完整接口路径会自动识别。基础地址默认使用 `chat_completions`，也可以设置 `responses` 或 `anthropic_messages`。以下是一个命令行配置示例。替换示例地址和模型后再使用，密钥通过环境变量传递。

```toml
[provider]
base_url = "https://gateway.example/v1/responses"
model = "your-model-id"
api_key_env = "RELAY_API_KEY"
response_format = "json_object"

[world]
experience_mode = "agent"
```

### 一次点单经过哪些模块

1. `bridge.py` 校验请求。场景和出杯共用任务状态与轮询代码，保留各自的任务 ID 和返回格式。等待时返回 HTTP 202，生成失败时返回 HTTP 503 和脱敏错误。
2. `world_bridge.py` 读取当天的剧情位置，决定下一幕是开场、选曲、点单、休息还是结算。`story_sources.py` 选择当天可见的事件和顾客，`narrative.py` 从事件提取角色关心的事情。
3. `scene_dialogue.py` 根据场景安排对白。生成式对白逐句校验，固定的点单文字由规则层插入，Jill 的输入不含顾客的私有状态对象。本地模式使用 `local_dialogue.py`。
4. `order_service.py` 在同一个 SQLite 事务中记录出杯、可播放的反馈和重试凭据。营业日模式同时更新收入和剧情进度。旧版独立场景不改变营业收入。可选的动态对白在事务提交后生成，写回前检查原订单和出杯事件。玩家若已在重试时确认本地反馈，迟到的动态对白不会再覆盖它。
5. `shift_flow.py` 处理场景确认，在同一事务内推进剧情、标记休息或结算。场景记录、请求去重、角色记忆和实际显示的对白由 `scene_history.py` 统一读写。事务提交后才写对白日志。
6. 恢复时按营业日、故事图版本和结果节点查询已提交的订单。重试同一杯直接重放记录，更换配方或用同一个请求 ID 提交不同内容会返回冲突。

### 营业日与模式切换

同一规则版本下切换模式时，bridge 使用原来的事件编号和时间重建对白，核对顾客、节点和分支，
再在一次 SQLite 事务中迁移剧情位置和已提交订单。已确认的开场、出杯收入、对白记录和记忆保留。
若顾客流程已经走完，但游戏还没确认结算，下一次准备营业时按营业日补结算一次，随后进入次日。

旧规则版本的未完成故事图仍会从开场重建。迁移按完整的场景编号、订单编号或 JSON 日期字段
识别当天记录，同步清理需要重放的对白收据。重建未来营业日不会重置当前收入或营业阶段。

### 点单与出杯

有固定角色剧情的日子沿用剧情座次。当前从第五天起，`story_sources.py` 先给上一晚没来的熟客留座。
其他人按是否需要休息、是否想重试上一杯、是否已在酒吧排序，同等条件按日轮换。疲劳、余钱不足和
同一杯连续两次没调对都会降低当晚的优先级。仍然接待三位不同的客人，名单在当天故事图就绪后固定。
两种模式都从顾客本人的近期行动中选话题。没有足够行动记录的旧档沿用剧情和轮换规则。

故事图先按营业日生成候选订单。顾客到店时，`order_service.visit_order` 才读取当前存档里的
服务记录，避免次日预生成过早锁定口味。只看已经结算的营业日，每位顾客最多读取自己最近两笔
实际提交的订单。模拟器事件、独立场景和未选中的出杯分支不参与。

- 顾客上次没喝到想要的酒，回访时会优先再点一次。同一款连续两次调错后，顾客会倾向换口味。
- 上次出杯合格时，顾客优先尝试不同的饮品。每人只从自己的配方中选择。
- 同一晚先保留已经出杯的口味，再为想重试的顾客预留口味。多人想重试同一种口味时按到店顺序分配，其他人选择各自菜单里的替代口味。

本地与在线模式共用这套规则，不额外请求模型。最终订单沿用故事图的订单编号，可能与预生成的配方不同。
玩家看到的订单会随场景保存，调酒判定、对白回退和重放均以实际下发的订单为准。

`story_graph.py` 按顾客顺序确定中场休息的时间。第三位顾客到店前休息，之后的点单和出杯
都使用下半场提示，沿用先前的歌单。中场存档保留已经完成的两笔订单、收入和剩余顾客。

本地模式只按说出口的口味和酒精要求判断替代饮品，配方可选酒精时也要满足顾客的酒精要求。
仅仅加了酒精不能算口味匹配。出杯时先保存实际饮品、收入以及对应反馈，再尝试可选的动态对白。
如果玩家在反馈显示前退出，重开场景时以已提交的饮品为准。

### 顾客聊什么

前四天，`off_duty.py` 根据角色剧情和阶段提供一段完整对话。例如 Alma 先发现客户资料误传，
几天后再谈查到的交接记录。之后由 `story_sources.py` 从上次打烊以来的行动里选题。
优先避开当晚别人刚聊过的事、这位熟客上次的话题和近期用过的台词。条件相同时选较近的行动。
到期的邀约和承诺不再当作还没兑现的计划。没有别的经历时允许重提同一件事。

`store.recent_visit_sources` 只看本次营业之前 30 天内已完成的出杯记录。按顾客、行动和对白版本
记录上次出现的日子，优先避开同一位客人已说过的台词，再尽量错开不同客人的相似话题。
四位熟客各自有完整的开场、接话、追问和告别。预生成和未选择的分支不会消耗台词。
出杯事件沿用原来的来源编号和 `dialogue_variant`。旧档不要求补字段。

`recollections.py` 把本次行动与两到五个营业日前的见闻配对。通过出杯记录的 `source_scene_id`
查找已确认的进店对白，核对日期、场景、顾客、原事件类型及本人开场说过的细节。没有可用记录
就只聊近况。Jill 和客人都可以先提起旧事。重提后该客人接下来两个营业日不再回顾，更早的素材
不再重复使用。这里只选取预写短句，旧对白原文、私信和另一人的经历不会作为回顾内容传给模型。
本地模式和 Agent 回退插入一轮接话，在线模式用同一轮接话替换对应的生成步骤，并单独检查开场是否谈及今天的事。

`local_dialogue.py` 和 Agent 模式的本地回退共用开场、回应、追问与告别。出杯后按实际提出订单时的
来源续谈。Jill 的收尾和顾客的回答成对呈现。离店由末行的 `departure` 标记和说话人确认，
台词可以随角色和情境变化。已存档的场景照原样重放。调错酒时先说明口味、酒精或配方问题，
再按角色分别回应，跳过成功分支的追问。
点单卡只显示调酒要求。旧版场景保留原来按日选择的回应。开店闲聊使用当天的公开消息或本地对白，
不会把几天前结束的城市事件当作今天的新消息。

### 启动与恢复

启动器在写入运行文件前持有系统文件锁，退出时操作系统会释放锁。发现旧 INI 时，只在能识别
会话且本机端口明确拒绝连接时替换文件。无法确认状态时保留原文件。启动器通过管道通知
bridge 退出，进程意外结束也会关闭管道。下一次启动先恢复上次配对存档的世界状态，
再创建本次会话的恢复点。回滚失败时保留恢复点供下次重试。

### 玩家实例

便携包的 `Start.cmd` 启动 `runtime/open-shift.pyz`。程序先定位本机 Steam 游戏，检查必要资源，在
`%LOCALAPPDATA%\OpenShift-Portable-版本号` 下临时构建独立副本并检查新增资源。通过后才更新
`instance.json`。下次启动按来源路径、文件大小和修改时间复用副本。检查范围包括原版与副本中的
EXE、DLL 以及 `answer`、`scripts`、`sounds` 下的文件。资源缺失或变化时创建新副本，
保留旧副本。玩家修改 `options.ini` 不触发重建。
`Check.cmd` 检查运行文件冲突后，用临时数据库和独立的运行时文件测试服务与第一天准备，不启动游戏。
正常启动时，GameMaker 仍通过本机 HTTP 访问 Python 服务，获取点单、结算结果和存档配对信息。

安装器为每个版本创建独立的实例根目录。实例包含补丁后的 `data.win`、可写的选项文件和
`open-shift-links.json`；原版 EXE、DLL 及 `answer`、`config`、`scripts`、`sounds` 等只读资源
通过 Windows 文件链接从 Steam 目录读取。链接创建失败时安装会停止，不会把完整 Steam 目录复制
到实例中。`install.json` 保存实例 ID、版本指纹、数据库和日志路径，卸载时只删除当前实例，
并拒绝以任何方式删除 Steam 原版目录。

玩家发行包不携带 UTMT、原版 `data.win` 或完整 patched `data.win`。开发构建阶段由 UTMT
生成独立文件，再构建 `data-win.delta`。OSDELTA3 记录输入和输出 FORM 的区块顺序、名称和长度。
重建时检查这些信息、复制范围和解压长度，不要求原版匹配固定 SHA-256。布局匹配仍不能保证
所有版本的脚本行为一致。文件摘要可以用于诊断，原生存档配对和卸载保护仍保留各自的完整性检查。

开发者先在本机用 UTMT 生成隔离的补丁文件，然后在仓库根目录运行以下 PowerShell 命令。
示例中的两个 `.win` 仅留在本地。省略 `--runtime` 生成轻量包，离线包使用
[Python 3.13.12 的 Windows embeddable package (64-bit)](https://www.python.org/downloads/release/python-31312/)。

```powershell
$env:PYTHONPATH = "src"
python -m open_shift build-data-delta --original-data-win work/original.data.win --patched-data-win work/patched.data.win --output work/data-win.delta
python packaging/build-portable.py --version 0.24.0-portable3 --delta work/data-win.delta --output work/out
python packaging/build-portable.py --version 0.24.0-portable3 --delta work/data-win.delta --output work/out --runtime work/python-3.13.12-embed-amd64.zip
```

### 角色记忆

`memories` 是角色隔离的长期记忆表。记忆包含 `source_type`（`direct`、`heard`、`rumor`、
`inferred` 或旧库的 `legacy`）、`confidence`、`visibility`、`canonical_key` 和 `archived`。
对话完成时只为实际参与者写入各自视角摘要：亲自发言者记录为亲历，其他在场者记录为听说；
未在场角色不会因为同一事件自动得到记忆。检索按重要度、相关标签、时效、可信度和未解决事项
确定性排序，并受数量和字符预算限制。重复或低价值记忆可以归档，高重要度、承诺和未解决事项不会被归档。

生成点单和出杯对白时，顾客的记忆提示只加入顾客自己的输入。Jill 能读到场景信息和已经说出的
台词。共用场景说明和导演提示都不能拼入顾客未公开的记忆。测试会检查发给 Jill 的完整内容。
检索的条数或字符预算耗尽时返回空列表。

角色在场资格、事件来源、营业日和读档后有效的记录由游戏规则与配对存档确定。
若替换检索或排序算法，应先限制到当前存档中该角色此刻可见的记录，并能从 SQLite 重建索引。
比较算法时可用同一份存档回放，检查能否找回上次服务的具体结果，以及是否误用了未发生的分支。

## 原版流程边界

阶段 19 之后，营业流程按原版链路运行：开店前对白和音乐选择由游戏控制；调酒和顾客场景
由 bridge 按场景请求提供动态内容；中场对白完成并收到 ACK 后进入原版休息/四头像存档页；
回到酒吧后再请求下一场景。bridge 不伪造原版房间状态，也不修改 Steam 原版目录。

## 营业日与城市新闻

`event_ledger.py` 写入城市新闻、事件链和角色剧情。每次写入都在同一事务中保存事件和对应的收据。
同一天已有选定的新闻时优先复用。旧存档若只有单条事件的收据，就补回当天的选择记录。
`event_schedule.py` 仍按营业日、世界种子和规则版本选择本地新闻。模型候选在事务外请求，
写入时再次检查当天选择，避免迟到的成功或失败响应覆盖前台已确定的结果。

预生成的新闻可能与当天新闻拥有相同的模拟时刻。`story_sources.py` 按选择收据中的营业日
和剧情阶段的 `stage_day` 判断可见性。平板、顾客选取和事件生成上下文共用此规则。
开场对白只取当天可见的公开消息。没有新闻时使用本地闲聊，避免把第一位客人的私人经历当作城市新闻。

`store.py` 通过 SQLite 索引按事件类型、新闻键和对白场景编号读取记录。
确认场景时按事件 ID 读取原事件，缺失的旧对白收据只需核对同一场景的记录。
索引在打开世界库时自动建立，保留已有事件、存档和故事图版本。

## 后台预生成

本地模式始终在本机准备营业日。Agent 模式默认关闭预生成，首次准备时可以同步请求城市事件候选，
顾客对白按场景生成。启用 `world.prefetch_days = 1` 后，`story_prefetch.py` 按营业日管理后台线程。
后台可以准备次日新闻。只有固定剧情日还会提前准备顾客和候选订单。其他日子等结算完成再安排客人。
玩家到达场景或实际出杯时，才按当时的记忆和结果请求对白。
显式调用 `prepare_daily_story_graph()` 仍可为尚未生成的营业日生成全部对白草稿。

前台和后台共用顾客、订单与分支构建逻辑。前台到达时若后台尚未完成，
可以立即写入本地骨架。SQLite 事务保留同日同版本第一份就绪的图和游标，迟到的候选不会
覆盖已经选定的事件。显式等待超时只记录取消请求，网络线程仍可能随后完成。

## 可观测性

启动器和 bridge 写入不含密钥的 `timing.log`。记录请求 ID、阶段、状态码、耗时、fallback、
房间切换和保存配对结果，便于按一次复现定位到 provider、bridge 或 GameMaker 客户端。记忆写入、
检索选择和压缩也会写入同一日志；SQLite 中保留原始事件和角色视角，便于解释角色为何知道某事。
安装后的运行会将 timing 事件写入 `timing.log`；没有配置日志路径的开发库调用默认不刷 stderr，
可用 `OPEN_SHIFT_TIMING_STDERR=1` 显式开启实时控制台输出。

### 只读诊断与回放

阶段 31 提供 `open-shift diagnose-world --db <open-shift.sqlite3>` 命令，用来检查一份已保存的
世界库。命令以 SQLite 只读模式打开数据库，不创建表、不写入元数据，也不会重新调用 provider。
输出是一份脱敏 JSON 报告：按营业日列出事件账本、已展示的对白 transcript、角色私有记忆、每日故事图
生成状态和游标进度；使用 `--day N` 可以只查看某一天。通过 `--timing-log` 和 `--dialogue-log` 可以
额外加载安装目录中的 JSONL 日志，日志记录与 SQLite 中已保存的 transcript 分开呈现，便于识别日志轮转
或丢行造成的差异。

诊断报告只保留支持复现所需的内容，并递归遮盖 API key、授权头、token、prompt、原始响应等敏感字段；
数据库完整路径不会写入报告。报告可以直接附到 Issue，玩家不需要上传 API Key、原版文件或可写存档。

### 对白质量边界

对白生成仍由 provider 提供草稿，规则层负责最终校验。除了语言、长度、说话人和调酒行为边界外，
同一场景内，若同一说话人重复一句去掉标点、空格后仍有至少四个字的台词，整段对白会回退到本地版本。
该检查同时覆盖顾客、Dana 和 Jill，不追加模型请求。
