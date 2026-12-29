# OPEN SHIFT 贡献指南

感谢你愿意参与 OPEN SHIFT。项目目标是把原版结局之后的酒吧生活扩展成一个可长期运行的
Agent 世界，同时保持原版角色核心、Jill 的玩家身份和 Steam 文件安全。

## 可以贡献什么

- 修复 GUI、安装器、启动器和原版流程中的体验问题
- 增加经过规则验证的城市事件、顾客安排和固定新闻
- 改进角色核心、对白合同、立绘白名单和回退文本
- 增加 SQLite 幂等、配对存档、日循环和长期 soak 测试
- 改进 README、安装说明、验收步骤和社区发布素材

阶段 20 的首个公开版本以 Windows x64 为目标；涉及 GameMaker、WebView2、PowerShell
或发行包的改动，请同时说明实际运行环境和兼容范围。

## 不要提交什么

- Steam 原版 `data.win`、游戏 EXE 或原版资源
- `reference-local/`、SQLite 数据库、API Key、运行时 INI 和生成的发行 EXE
- 把参考 Mod 的剧情、对白或世界设定直接搬入 OPEN SHIFT
- 让 Agent 改写不可变角色核心，或让未选择的候选分支影响世界状态

## 开发与验证

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```

如需检查长期重复，设置好上面的 `PYTHONPATH` 后，单独运行
`python tests/dialogue_soak.py --days 365 --seed 7`。它在临时世界中用本地模式每天接待三人，
按原单正确出杯，结算后重开服务。测试结束即清理临时存档，不需要游戏或 API。

`story` 排除了点单卡和品酒句，`without name` 隐去品酒句中的酒名，`tasting form` 还会隐去口味。
Jill 直接报酒名的两句收尾没有品酒句，仍保留追问和告别参与故事统计。
按同一位客人逐字比较，首次出现不算重复。`<=7d` 和 `<=30d` 统计距离上一次相同对白不超过
相应天数的次数，`median gap` 是重复间隔中位数。整段开店对白单独统计。

涉及 GameMaker 或发行包的改动，还应说明：

- Steam 原版是否保持只读
- 隔离副本是否完成 UTMT 往返验证
- 是否做了真实或 MockProvider 验收
- 是否新增了安全边界或迁移说明

## 提交信息与 PR 标题

提交信息使用英文，标题遵循 Conventional Commits 的 `type: description` 或
`type(scope): description` 格式。用半角冒号和一个空格，简短说明这次改动。
描述以动词原形开头。需要补充原因或兼容性说明时，空一行后用英文写正文。

```text
feat: add a portable Windows package
fix(launcher): preserve the selected game mode during repair
docs: explain how to run the portable package
test: cover save recovery across shifts
```

## 提交 PR

PR 标题沿用上述英文格式，方便合并时直接作为提交标题。

PR body 使用维护者模板的中文结构：`## 为什么`、`## 改动`、`## 验证`；只有确实
有长期价值时才增加其他章节。请在 PR 中保留可复现的测试结果，不要提交密钥或生成文件。
