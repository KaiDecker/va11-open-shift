# OPEN SHIFT 架构

## 运行边界

OPEN SHIFT 由三部分组成：

- GameMaker 补丁：复用原版房间、文本框、调酒器、音乐选择和存档页面；
- 本地 Python bridge：负责认证回环 HTTP、场景队列、调酒结算、存档配对和诊断；
- SQLite 世界库：保存角色状态、事件、剧情游标、每日流程和配对存档。

DeepSeek 只提出受限的行动、世界事件或对白草稿。规则层验证并提交结果，模型不能直接修改
现金、关系、时间、存档或剧情游标。API Key 只通过当前 Windows 用户的 DPAPI 保存。

玩家可以在启动器选择两种体验：`local` 本地无 API 模式只生成确定性的口味点单和简短出杯反馈，
不读取 API Key，也不发起 provider 请求；`agent` 模式保留 DeepSeek 事件、记忆和动态对白。两种模式
共用调酒、收入、存档和跨日规则，但使用不同的每日故事图版本，切换模式不会复用另一模式的对白缓存。

### 营业日与模式切换

同一规则版本下切换模式时，bridge 使用原来的事件编号和时间重建对白，核对顾客、节点和分支，
再在一次 SQLite 事务中迁移剧情位置和已提交订单。已确认的开场、出杯收入、对白记录和记忆保留。
若顾客流程已经走完，但游戏还没确认结算，下一次准备营业时按营业日补结算一次，随后进入次日。

旧规则版本的未完成故事图仍会从开场重建。迁移按完整的场景编号、订单编号或 JSON 日期字段
识别当天记录，同步清理需要重放的对白收据。重建未来营业日不会重置当前收入或营业阶段。

### 点单与出杯

新建故事图时按营业日轮换顾客的饮品偏好，优先选择当晚尚未点过的口味。当天的角色事件用完后，
后续营业日按顾客轮换，并从事件账本取各自最近的叙事事件。实际开场、对白生成和回退都沿用
图中确定的订单。读档不会为了更新菜单而重置已生成的营业日。

本地模式只按说出口的口味和酒精要求判断替代饮品，配方可选酒精时也要满足顾客的酒精要求。
仅仅加了酒精不能算口味匹配。出杯时先保存实际饮品、收入以及对应反馈，再尝试可选的动态对白。
如果玩家在反馈显示前退出，重开场景时以已提交的饮品为准。

### 玩家实例

便携包的 `Start.cmd` 启动 `runtime/open-shift.pyz`。程序先定位本机 Steam 游戏，检查必要资源，在
`%LOCALAPPDATA%\OpenShift-Portable-版本号` 下临时构建独立副本并检查新增资源。通过后才更新
`instance.json`。下次启动按来源路径、文件大小和修改时间复用副本。它不依赖安装器、WebView2 或目录链接。
`Check.cmd` 用临时数据库和独立的运行时文件测试服务与第一天准备，不启动游戏。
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
python packaging/build-portable.py --version 0.24.0-portable1 --delta work/data-win.delta --output work/out
python packaging/build-portable.py --version 0.24.0-portable1 --delta work/data-win.delta --output work/out --runtime work/python-3.13.12-embed-amd64.zip
```

### 角色记忆

`memories` 是角色隔离的长期记忆表。记忆包含 `source_type`（`direct`、`heard`、`rumor`、
`inferred` 或旧库的 `legacy`）、`confidence`、`visibility`、`canonical_key` 和 `archived`。
对话完成时只为实际参与者写入各自视角摘要：亲自发言者记录为亲历，其他在场者记录为听说；
未在场角色不会因为同一事件自动得到记忆。检索按重要度、相关标签、时效、可信度和未解决事项
确定性排序，并受数量和字符预算限制。重复或低价值记忆可以归档，高重要度、承诺和未解决事项不会被归档。

生成对白时，bridge 只把当前说话角色已经检索到的少量记忆格式化为提示线索，并保留亲历、
听说、传闻或推断的来源标记。该线索有独立的字符预算，不会把其他角色的私有记忆带入提示，
也不能直接改写关系、金钱、事件或剧情游标。

## 原版流程边界

阶段 19 之后，营业流程按原版链路运行：开店前对白和音乐选择由游戏控制；调酒和顾客场景
由 bridge 按场景请求提供动态内容；中场对白完成并收到 ACK 后进入原版休息/四头像存档页；
回到酒吧后再请求下一场景。bridge 不伪造原版房间状态，也不修改 Steam 原版目录。

## 后台预生成

本地模式始终在本机准备营业日。Agent 模式默认关闭预生成，首次准备时可以同步请求城市事件候选，
顾客对白按场景生成。启用 `world.prefetch_days = 1` 后，bridge 在后台线程准备次日事件与故事图，
前台准备营业和读取开场无需等待后台网络请求。

前台骨架和后台完整图使用同一套顾客、订单与分支构建逻辑。前台到达时若后台尚未完成，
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
同一角色在同一场景中重复较长的逐字台词也会被拒绝并触发本地回退，避免连续营业时出现机械复读。
