# OpenRouter 编程助手 · 可控的 API 调用与工具执行

基于 CodeCrafters Python 练习扩展的本地命令行助手。可以读取项目文件、按技能模板发起任务，显式授权后可以修改文件或执行指定命令。适合演示编程 Agent 如何处理限流、工具重复和失败恢复。

[工程案例与三分钟演示](docs/api-reliability.md) · [请求与工具循环](app/runtime.py) · [本地 HTTP 验收](tests/test_http_cli.py)

## 先看 Git 回归定位演示

一次提交改动三处，哪一处引发回归？在独立目录逐段撤销、单独加回并重复对照。定位成功就跳过模型请求，测试仍保持失败。两个命令分别演示单点定位和两个错误导致的误判风险，使用临时 Git 仓库，无需模型密钥。

```powershell
uv sync --locked
uv run --locked python -m bench.git_demo
uv run --locked python -m bench.git_demo --two-faults
```

在当前工程对比未提交修改可运行 `uv run --locked python -m app.triage --probe-base HEAD`。限可信项目，会重复执行测试。8 个新合成样例中，逐段复测通过 64 次独立运行定位了 8 个注入点。另一次实验中，模型 34 次调用中有 25 次选择了列表首项。只有一组在所有轮换中始终选同一函数，且该函数选错了。

[三分钟讲解、限制与复现方法](docs/change-isolation.md) · [轮换实验记录](docs/measurements/challenge.json) · [复测记录](docs/measurements/isolation.json)

## CI 失败定位与模型复核

当一条测试同时涉及文件写入、429 重试与 Token 计量，如何找出先查哪个函数？诊断器对比通过和失败测试覆盖的代码，结合断言字段和异常栈给出最多 5 个候选与复测命令。默认离线运行。模型只在明确启用时参与复核，不能执行工具或改变测试结论。

```powershell
uv sync --locked
uv run --locked python -m app.triage.demo
uv run --locked python -m app.triage.demo read_result
uv run --locked python -m app.triage
```

前两条演示分别复现定位成功和首选失误，全部改动只发生在临时副本。最后一条命令运行测试并生成 triage.json。

**前两轮推理实验**　GitHub Actions 临时运行 Qwen2.5-Coder-1.5B，共 24 次 API 请求。6 个注入故障中，本地首选命中 4 个，前五覆盖全部。第一轮片段输入减少 78.91%，模型命中从 3 个降至 2 个。第二轮交换候选顺序后，6 组只有 1 组选中相同函数。因此常规 CI 只用本地诊断，另提供 --verify-order 按需检查判断是否稳定。

[三分钟复现、实验设计与数据边界](docs/ci-diagnosis.md) · [上下文对照](docs/measurements/context.json) · [顺序对照](docs/measurements/order.json)

## 断点恢复

执行 `uv run --locked python -m app.restart_demo`，观察同一个写文件动作在两个中断时间点的恢复行为。离线演示只使用临时目录和模拟响应。

真实任务可在原命令后加 `--session review01`，用 `uv run --locked python -m app.main --resume review01` 继续。未指定名字时保持原有无存档行为。启用存档会在用户主目录明文保存任务内容。遇到 `outcome_unknown` 先核对文件或命令结果。

[恢复流程图、实操、故障解释与面试追问](docs/recovery.md)

## 先试故障演示

仓库使用 Python 3.14 和 uv。安装依赖后，故障演示和回归测试都无需 API 密钥，不访问模型服务。

```powershell
uv sync --locked
uv run --locked python -m app.demo
uv run --locked python -m unittest discover -s tests -v
```

演示依次复现 429 后恢复、重复读取同一文件、401 鉴权失败。观察输出里的 `requests`、`retries` 和 `tool_calls`。第一次试验共发起 3 次模拟请求，其中重试 1 次，文件只读取 1 次。

## 使用真实 API

先在本机配置环境变量 `OPENROUTER_API_KEY`。默认连接 OpenRouter，沿用原模型配置，可通过 `--model` 选择模型。兼容端点可通过 `OPENROUTER_BASE_URL` 指定，请确认该地址可信。提示词、技能元数据、选中的技能正文、读取内容和工具结果会发往配置的端点，可能产生费用。

```powershell
uv run --locked python -m app.main -p "读取 pyproject.toml，解释项目要求的 Python 版本和直接依赖" --stats
uv run --locked python -m app.main -p "运行单元测试并总结失败项" --allow-command "python -m unittest discover -s tests" --stats
```

| 选项 | 行为 |
|---|---|
| `--max-requests 8` | 整个任务最多尝试 8 次 API 请求，含重试，可设 1 至 30 |
| `--seconds 60` | 默认 60 秒任务预算，可设 1 至 300，按剩余时间控制下一步 |
| `--stats` | 标准输出仅保留答案，标准错误额外输出 JSON 统计，失败时附错误码 |
| `--allow-write` | 开启 Write，允许在工程内创建或替换文件，建议先保存工作区差异 |
| `--allow-command` | 可多次指定。模型只能选择列出的完整命令，每条每次任务最多一次，直接启动子进程 |

默认仅提供 Read。文件工具使用工程相对路径和正斜杠，禁止越界、符号链接及部分敏感路径。读写单文件上限 16 KiB，命令回传最多 16 KiB，消息历史序列化上限 96 KiB。每次请求最多生成 1024 个 Token。工具和授权命令仅适用于可信工程，命令仍具有当前用户权限。

本分支修改了原练习的默认写入和命令权限。需要原挑战行为时请使用原分支。以下保留 CodeCrafters 来源及技能练习说明。

[![progress-banner](https://backend.codecrafters.io/progress/claude-code/21244232-1ee2-4e58-a2eb-c6d97d895a2a)](https://app.codecrafters.io/users/DESTINY-QAQ?r=2qF)

This is a starting point for Python solutions to the
["Build Your own Claude Code" Challenge](https://codecrafters.io/challenges/claude-code).

Claude Code is an AI coding assistant that uses Large Language Models (LLMs) to
understand code and perform actions through tool calls. In this challenge,
you'll build your own Claude Code from scratch by implementing an LLM-powered
coding assistant.

Along the way you'll learn about HTTP RESTful APIs, OpenAI-compatible tool
calling, agent loop, and how to integrate multiple tools into an AI assistant.

**Note**: If you're viewing this repo on GitHub, head over to
[codecrafters.io](https://codecrafters.io) to try the challenge.

# Passing the first stage

The entry point for your `claude-code` implementation is in `app/main.py`. Study
and uncomment the relevant code, and submit to pass the first stage:

```sh
codecrafters submit
```

# Stage 2 & beyond

Note: This section is for stages 2 and beyond.

1. Ensure you have `uv` installed locally.
2. Run `./your_program.sh` to run your program, which is implemented in
   `app/main.py`.
3. Run `codecrafters submit` to submit your solution to CodeCrafters. Test
   output will be streamed to your terminal.

# Skills 扩展：vh1

本关在现有 `app/main.py` 中实现，无需另外创建一个项目文件夹。
程序启动时会扫描**当前工作目录**下的 `.claude/skills/*/SKILL.md`，
使用 PyYAML 解析 frontmatter，把各技能的名称和描述放进第一条 system 消息。
VH1 只公布技能信息，不把技能正文放进提示词；JD8 在此基础上增加 `/技能名` 调用。

CodeCrafters 测试会自动创建技能目录；本地体验时，可以在本项目中新建：

```text
.claude/
└── skills/
    └── apple/
        └── SKILL.md
```

`SKILL.md` 示例（目录名与 `name` 一致）：

```markdown
---
name: apple
description: Deploys the apple service to production.
---

Run the deploy script and report the version that was deployed.
```

在项目目录中安装依赖并运行（需已安装 uv 和 Python 3.14）：

```powershell
uv sync --locked
$env:OPENROUTER_API_KEY = "你的 API key"
uv run -m app.main -p "Which skill would help me deploy the apple service? Respond with only the skill name."
```

本地回归测试不需要 API key，也不调用外部模型：

```powershell
uv run -m unittest discover -s tests -v
```

本目录已准备好 `.venv` 时，也可以直接使用项目的 Python，无需激活环境：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

本地目录的 `origin` 连接到 GitHub 仓库，`codecrafters` 连接到平台专用仓库。
平台提交分支为 `master`。本机已安装官方 CLI，可以在项目目录运行：

```powershell
& "$env:LOCALAPPDATA\Programs\codecrafters\codecrafters.exe" submit
```

# Skills 扩展：JD8

JD8 新增 `resolve_skill_prompt()`，在第一次请求模型之前处理用户输入：

1. 普通提示词直接保留。
2. 输入以 `/` 开头时，取第一个单词作为技能命令，例如 `/apple` 对应 `apple`。
3. 读取 `.claude/skills/apple/SKILL.md`，跳过 frontmatter，只保留结束标记之后的正文。
4. 用正文替换原始 `/apple`，作为 `role=user` 的消息发送给模型。
5. 继续使用原来的 Agent 循环；所有技能的名称和描述仍在 system 消息中。

例如，将 `apple/SKILL.md` 的正文写为：

```text
Respond with exactly one word: blueberry
```

设置好 `OPENROUTER_API_KEY` 后，在项目目录执行：

```powershell
.\.venv\Scripts\python.exe -m app.main -p "/apple"
```

模型应输出 `blueberry`。这里的对应关系是“文件夹名称 → 技能正文”，
输出单词来自正文，程序没有写死答案。

只加载被点名技能的正文，其他技能保持名称和描述级别，避免冲突指令。
未知技能、非法名称或缺失 frontmatter 标记会在请求模型前报错。
正文内部的 Markdown 分隔线会被保留。
本分支支持 `/review src/app.py` 形式的参数。若正文含 `$ARGUMENTS`，则替换为命令后面的文本，否则将参数追加到正文末尾。未传参数时保留原文。暂未实现 `$1` 等位置参数。
