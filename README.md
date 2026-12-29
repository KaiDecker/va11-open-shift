# OPEN SHIFT

![OPEN SHIFT 实机画面：第一天世界状态](assets/screenshots/acceptance-day1-world-state.png)

OPEN SHIFT 是一个基于 VA-11 HALL-A Windows 版的社区 Mod。它发生在原版结局之后：Jill 继续在酒吧工作，而每天遇到的人和城市里的事情会慢慢发生变化。

这个项目的想法，部分来自 Coffee Talk 的 Endless Mode：酒吧经营可以一直进行下去，人物也可以在持续的对话里慢慢展开自己的生活。OPEN SHIFT 想把这种感觉放进 VA-11 HALL-A 的酒吧、调酒和像素世界里。它不是 Coffee Talk 的官方项目，也不代表原作者或发行商。

## 现在能体验什么

- 使用原版调酒器、音乐选择和存档页面；
- 在酒吧接待顾客、按订单调酒，并看到顾客的反应；
- 体验每天不同的对白和世界状态；
- 从第一天继续到第二天，并在中场休息时保存进度；
- 启动器可选择本地无 API 模式（口味点单 + 调酒流程）或 Agent 在线模式（动态事件与对白）；两者都保留原版营业、存档和跨日流程。

当前源码版中，熟客会记住上次的点单结果。上次没喝成的酒，客人可能会再点一遍。连续两次没调对，客人会倾向换个口味。本地和在线模式都支持这一点。

打烊后，角色会工作、休息、互相联系和赴约。前四天保留固定剧情，从第五天起，昨晚没来的熟客会优先回访。其余座位会考虑疲劳、手头的余钱和上次没喝成的酒。每天仍接待三位客人。这些变化在本地计算，不额外调用模型。

本地和 Agent 模式都会把店外经历带到吧台。四位熟客各有自己的说话习惯，Jill 也会记得她们说过的话。比如 Sei 几天前聊过夜市接人，这次说起认路，Jill 可能问她还记不记得夜市的路。Sei 记得每个出口，却想不起摊上卖什么。

选话题时会参考最近 90 个已结算营业日，尽量避开同晚撞题和近期说过的台词。客人两到五个营业日前亲口提过的事，和今天的话题有关时才会聊起。熟悉的话题偶尔也会有不同的结尾。比如 Jill 问起上班前做了什么，客人会按当天实际发生的顺序回答。

本地模式下，熟客偶尔会比较这次和上次喝到的口味。每满 30 个营业日，Dana 和 Jill 还可能在开店前聊聊最近卖得最好的两款酒。长期游玩仍会遇到相同的开场和短句。

这是一个仍在开发中的 Windows 公开预览版。对话数量和人物关系还会继续调整，当前版本适合体验和反馈，不代表最终完成度。

<p align="center">
  <img src="assets/screenshots/acceptance-day2-world-state.png" alt="OPEN SHIFT 实机画面：Jill 房间与 O.S. DAY 2" width="68%">
</p>

<p align="center">
  <img src="assets/screenshots/acceptance-dana-opening.png" alt="OPEN SHIFT 实机画面：Dana 开店前对白" width="68%">
</p>

<p align="center">
  <img src="assets/screenshots/acceptance-music-selection.png" alt="OPEN SHIFT 实机画面：原版音乐选择" width="68%">
</p>

<p align="center">
  <img src="assets/screenshots/acceptance-order-details.png" alt="OPEN SHIFT 实机画面：顾客订单与调酒" width="68%">
</p>

<p align="center">
  <img src="assets/screenshots/acceptance-break-save.png" alt="OPEN SHIFT 实机画面：中场休息存档页面" width="68%">
</p>

## 开始游戏

目前只支持 Windows。你需要：

- 自己购买并安装的 VA-11 HALL-A Steam 版本；
- 仅在选择 Agent 模式时需要所选服务的 API Key，本地模式无需密钥；
- 一台能够运行原版游戏的 Windows x64 电脑。

### 便携测试包

如果拿到的是带 `Start.cmd` 的 ZIP，完整解压到 Steam 游戏目录之外，保持 Steam 开启，双击 `Start.cmd`。进入游戏后选择 **Extra Chapters → O.S.**。默认本地模式无需密钥或安装器。首次运行会在当前用户目录生成独立游戏副本，之后复用。

- **offline** 自带 Python 运行时，适合没有安装 Python 的电脑。
- **lite** 包内没有 EXE，需要电脑已安装 Python 3.11 或更新版本。
- 找不到游戏时，把游戏文件夹拖到 `Start.cmd` 上。自检用 `extras/Check.cmd`，在线模式用 `extras/Agent.cmd`。

完整说明见[便携包快速开始](packaging/PORTABLE.txt)。[Releases](https://github.com/KaiDecker/va11-open-shift/releases) 中使用 `OpenShiftSetup.exe` 的旧预览包仍按[安装器说明](packaging/INSTALL.md)操作。

### 使用官方 API 或中转站

新版便携包中运行 `extras/Agent.cmd`。按回车沿用默认的 DeepSeek，或选择 OpenAI、Claude、Gemini，按服务商提供的名称填写模型 ID。选择「自定义 / 中转站」时，粘贴完整接口地址即可识别协议。只填基础地址时，请保留服务商要求的版本路径（如 `/v1`），再按提示选择协议。

| 服务使用的协议 | 完整地址示例 |
| --- | --- |
| Chat Completions | `https://gateway.example/v1/chat/completions` |
| Responses | `https://gateway.example/v1/responses` |
| Claude Messages | `https://gateway.example/v1/messages` |

- 如果服务拒绝 `response_format`，用自定义入口选择「兼容模式」。游戏仍会检查返回的 JSON。
- 给配置取名后，下次可以按编号切换。名称留空只用一次。配置位于 `%LOCALAPPDATA%\OpenShift\providers`，可编辑或删除对应的 TOML 文件。
- 确认窗口显示的目标地址可信后再输入密钥。服务会收到游戏上下文。便携包不保存密钥，只有 DeepSeek 官方地址会复用 `OPEN_SHIFT_API_KEY`。
- 想先测试连接，在包目录运行 `.\extras\Agent.cmd --test-provider`。它会发出一次可能计费的示例请求，校验返回的行动，不读取游戏存档。离线自检仍用 `extras/Check.cmd`。

## 遇到问题

如果安装失败、游戏流程卡住，或者对白和原版流程明显不一致，请在 Issue 中说明：

- 使用的版本号；
- 卡在哪一天、哪个房间或哪一步；
- 能稳定复现的操作顺序；
- 脱敏后的日志片段（不要上传 API Key）。

也可以先阅读 [安装说明](packaging/INSTALL.md) 和 [贡献指南](CONTRIBUTING.md)。

## 参与项目

欢迎提交代码、测试结果、对白建议、角色设定校对和安装体验反馈。提交 PR 前请先看 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 项目边界

- 不提交或分发 Steam 原版的 `data.win`、游戏 EXE、原版资源、存档、数据库或 API Key；
- 补丁只写入 Steam 游戏的隔离副本；
- 原版台词和资源只用于研究流程与风格，不直接打包进项目；
- 动态生成的内容仍受项目规则和游戏流程约束，不会直接改写原版文件。

想了解实现方式，可以阅读 [架构说明](docs/architecture.md)、[路线图](docs/roadmap.md) 和 [后续蓝图](docs/future-blueprint.md)。维护者发布前使用的检查表在 [RELEASE_CHECKLIST.md](RELEASE_CHECKLIST.md)。
