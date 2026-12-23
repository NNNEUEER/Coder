# Coder

Coder 是一个在终端中运行的编程智能体。你可以指定一个 Git 仓库，用自然语言描述问题，让模型调用工具阅读源码、修改文件、运行测试，并把代码差异和执行过程保存下来。遇到敏感操作时可逐次审批，任务中断后可从本地检查点继续。

本项目基于**字节跳动（ByteDance）开源的 [Trae Agent](https://github.com/bytedance/trae-agent)** 二次开发，由本仓库独立维护。本仓库在原有执行循环上增加了工具审批和 SQLite 断点恢复。Coder 提取了上游的命令行运行核心，保留了 `trae-cli` 命令和 `trae_agent` Python 包名。上游的基准评测、测试套件和 CI 工作流未随核心代码迁入。

## 快速开始

### 1. 安装

准备好 Git、[uv](https://docs.astral.sh/uv/) 和 Python 3.12。以下命令均从 Coder 仓库运行。

```bash
git clone https://github.com/NNNEUEER/Coder.git
cd Coder
uv sync --locked --no-dev --extra evaluation
uv run --no-sync trae-cli --help
uv run --no-sync trae-cli tools
```

当前 CLI 启动时会导入 `docker` 和 `pexpect`，这两个 Python 包在 [pyproject.toml](pyproject.toml) 的 `evaluation` 依赖组中。本机模式无需启动 Docker 服务。

<a id="configuration"></a>

### 2. 配置模型

在仓库根目录新建 `trae_config.yaml`。下面的配置只启用一个模型和四个内置工具。将 `your-model-id` 替换成账号可用、支持工具调用的模型 ID。这里的 `openai` 适配器调用 Responses API。

```yaml
agents:
  trae_agent:
    model: coder
    max_steps: 20
    enable_lakeview: false
    tools: [bash, str_replace_based_edit_tool, sequentialthinking, task_done]

model_providers:
  openai:
    provider: openai
    api_key: ""

models:
  coder:
    model_provider: openai
    model: "your-model-id"
    max_tokens: 4096
    temperature: 0.2
    top_p: 1
    top_k: 0
    max_retries: 2
    parallel_tool_calls: false
```

`agents.trae_agent.model` 引用的是 `models` 下的配置名 `coder`，实际发送给服务商的模型 ID 写在 `models.coder.model`。保留空的 `api_key` 字段，在本地 `.env` 文件中设置密钥，或使用同名环境变量。

```dotenv
OPENAI_API_KEY=your-api-key
```

```bash
uv run --no-sync trae-cli show-config
```

`show-config` 可检查服务商、模型、密钥加载状态和步数上限。它不会发起推理请求。`.env` 和 `trae_config.yaml` 已在 [.gitignore](.gitignore) 中排除。

其他适配器包括 Anthropic、Azure OpenAI、Google、OpenRouter、豆包和 Ollama。切换时请同步调整 `model_provider` 和对应的服务商配置。需要步骤摘要或外部工具时，可参考[完整配置示例](trae_config.yaml.example)，其中启用了 Lakeview 和 Playwright MCP。

### 3. 运行第一个任务

先让 Coder 解释自己的命令行入口。

```bash
uv run --no-sync trae-cli run "阅读 pyproject.toml 和 CLI 源码，说明 trae-cli run 如何启动任务。不要修改文件。" --working-dir .
```

> **执行权限**　默认情况下，命令和文件编辑使用当前用户的权限。提示词中的“不要修改文件”无法限制工具权限。请在可信项目中运行，开始前先检查 `git status`，并妥善保存已有改动。

## 修改代码与检查结果

假设同级目录 `../demo` 是一个 Git 仓库，其中已跟踪的 `calc.py` 把加法误写成了减法。下面的命令要求 Coder 修复问题，并分别保存补丁和执行轨迹。

```bash
uv run --no-sync trae-cli run "修复 calc.py 中 add(2, 3) 返回 -1 的问题，运行相关测试并说明结果。" --working-dir ../demo --must-patch --patch-path fix.patch --trajectory-file trajectories/fix.json
git -C ../demo diff
```

| 检查项 | 这个例子中的行为 |
| --- | --- |
| 工作区 | 工具直接修改 `../demo` 中的文件。请检查实际差异和测试输出。 |
| `--must-patch` | 模型发出 `task_done` 后，程序按路径规则滤掉测试相关改动。若剩余差异为空，模型会收到提示并继续尝试，直至达到步数上限。 |
| `--patch-path` | 本机模式下写入 `../demo/fix.patch`，内容是完整的 `git diff`，包含已有的未暂存改动和测试改动。已暂存的变更和未跟踪的新文件不会出现在这份差异中。 |
| `--trajectory-file` | 相对启动目录解析，写入 `Coder/trajectories/fix.json`。省略参数时自动生成 `trajectories/trajectory_YYYYMMDD_HHMMSS.json`。 |

排查失败时，先看轨迹中的 `success` 和 `final_result`，再从 `agent_steps` 定位出错的步骤，用 `llm_interactions` 对照模型的输入和响应。轨迹可能包含源码、命令输出和敏感信息，分享前请先检查。`success` 只代表任务满足了 Agent 的结束条件，测试结果仍需单独核对。

其他常用命令包括从文件读取任务、启动交互模式和查看参数说明。

```bash
uv run --no-sync trae-cli run --file task.md --working-dir ../demo --max-steps 30
uv run --no-sync trae-cli interactive
uv run --no-sync trae-cli run --help
```

## 一次任务如何执行

| 阶段 | 代码入口 | 主要工作 |
| --- | --- | --- |
| 接收任务 | [cli.py](trae_agent/cli.py) · [config.py](trae_agent/utils/config.py) | Click 解析参数，加载配置，确定目标目录和终端界面。 |
| 初始化 | [Agent.run](trae_agent/agent/agent.py) · [TraeAgent.new_task](trae_agent/agent/trae_agent.py) | 将系统提示、项目路径和问题描述组成初始消息，按配置发现 MCP 工具。 |
| 请求模型 | [BaseAgent.execute_task](trae_agent/agent/base_agent.py) · [LLMClient](trae_agent/utils/llm_clients/llm_client.py) | 在步数上限内循环，将消息和工具定义交给对应的模型客户端。 |
| 执行工具 | [ToolExecutor](trae_agent/tools/base.py) · [工具注册表](trae_agent/tools/__init__.py) | 按工具名分发调用，通过 `call_id` 关联请求与结果，将输出或错误交给模型处理。 |
| 判定完成 | [TraeAgent](trae_agent/agent/trae_agent.py) · [TrajectoryRecorder](trae_agent/utils/trajectory_recorder.py) | 识别 `task_done`，按需检查 Git 差异，记录执行结果并按参数导出补丁。 |

任务进入 `RUNNING` 后，通常会重复“模型请求 → 工具执行 → 结果回传”。通过完成检查后进入 `COMPLETED`。工具返回的错误可以由模型在下一轮处理，步骤抛出未处理异常或耗尽步数时，任务进入 `ERROR`。

## 工具与运行环境

- **本机工具**　`bash` 执行命令，`str_replace_based_edit_tool` 读写文本，`json_edit_tool` 编辑 JSON。Windows 下 `bash` 工具实际使用 `cmd.exe`。可选的 [ckg](trae_agent/tools/ckg_tool.py) 使用 Tree-sitter 解析代码，用 SQLite 索引函数、类和方法。
- **MCP 扩展**　在 `mcp_servers` 中配置服务的启动命令和参数，再将服务名加入顶层 `allow_mcp_servers`。[MCP 客户端](trae_agent/utils/mcp_client.py) 通过标准输入输出与外部进程通信。只启用可信服务。
- **Docker 模式**　[DockerManager](trae_agent/agent/docker_manager.py) 管理容器、项目挂载和持久 Bash 会话。[DockerToolExecutor](trae_agent/tools/docker_tool_executor.py) 将命令执行、文本编辑和 JSON 编辑送入容器。模型客户端、MCP 服务和其余工具仍在宿主机运行。

在 Linux 或 WSL 中准备好 Docker CLI、运行中的 Docker 服务和带 Bash 的镜像后，可从仓库根目录运行以下命令。

```bash
uv run --no-sync trae-cli run "检查项目依赖并运行测试" --working-dir ../demo --docker-image python:3.12 --docker-keep false
```

首次使用会调用 PyInstaller 打包编辑工具，构建过程会清理仓库根目录的 `dist/`。显式指定的工作目录以**读写方式**挂载到容器的 `/workspace`。`--docker-keep false` 会在任务结束时清理本次新建的容器，宿主机上的文件改动会保留。

## 工具审批与中断恢复

开始执行前，Coder 会生成一个带时间戳的任务 ID。使用 `Ctrl+C` 中断后，可以在下一次 `run` 或 `interactive` 启动时选择旧任务。输入 `y` 会忽略这次的新需求，输入 `n` 会删除该旧任务的本地记录并开始新任务。直接回车保留记录。运行中的任务不会被另一进程接管。

```bash
uv run --no-sync trae-cli tasks
uv run --no-sync trae-cli resume TASK_ID
uv run --no-sync trae-cli resume TASK_ID --config-file trae_config.yaml --console-type rich --max-steps 40
uv run --no-sync trae-cli abandon TASK_ID
```

将 `TASK_ID` 替换为列表中的完整 ID。`--max-steps` 是包含已执行步数的总上限。放弃任务会删除本地检查点，已写入的文件、外部服务上的操作和保留的容器不会回滚。

### 审批规则

[权限策略](trae_agent/tools/policy.py) 和[审批管理器](trae_agent/tools/approval.py) 位于本机、Docker 和 MCP 工具的共同调度入口。

| 判定 | 典型操作 | 执行方式 |
| --- | --- | --- |
| `ALLOW` | 工作区内普通文本读写、针对普通文件的简单搜索 | 按原顺序执行。启用并行时，同批独立的只读文件操作可并发执行。 |
| `ASK` | 越界访问、敏感文件、复合命令、外部 MCP 调用、无法核实的挂载 | 展示工具、参数和风险，等待一次性授权。 |
| `DENY` | 直接访问任务状态文件、策略识别出的根目录删除命令 | 拒绝执行，普通审批无法放行。 |

Simple 和 Rich 模式都需要输入 `y` 或 `yes` 并回车才会批准。拒绝时可以补充原因或后续安排。整批工具先审批再调度，任一调用被拒绝会取消同批中尚未开始的操作。模型会收到每个调用对应的结果和用户补充说明，再决定下一步。审批期间关闭终端或中断会保留待审批状态。

本机的简单命令按项目根目录解析，不受之前 `cd`、Shell 别名或环境变量影响。纯文本 `echo`、`pwd`、`ls`、`dir`、普通文件的 `cat`、`type`、`head`、`tail` 以及指定文件的字面搜索（如 `rg -n add calc.py`）可直接执行。每次读取的文件内容合计上限为 8 MiB。脚本、测试命令、变量展开、重定向、复合命令和 Docker 内的 Shell 命令仍需逐次审批。批准一次脚本不会改变后续简单读取的权限。

### 重复失败处理

[LoopDetector](trae_agent/agent/loop_detector.py) 按工具调用顺序比较参数和错误信息，忽略调用 ID 以及错误中的字节地址、行号等变化。用户拒绝和未执行的调用不计为执行失败。

- 相同调用连续失败 2 次，提示模型更换参数或工具。
- 相同调用或同一工具的同类错误连续出现 3 次，暂时停用该工具，要求模型换方案。其他工具成功取得进展后解除限制。单纯输出文本、查询当前路径、重启 Shell 或调用思考工具不会重置计数。
- 模型下一次仍请求被停用的工具，或累计连续 5 次执行失败，任务进入 `PAUSED`。尚未执行的调用记为 `SKIPPED`，每个调用保留原始 `call_id`。已开始的并行读取会等到返回结果再统一判断。

检查现场后用 `trae-cli resume <task_id>` 继续。主动恢复这类暂停会重置失败计数，模型能看到原来的失败原因和跳过记录。普通异常中断则会从已有检查点还原计数。原有 `--max-steps` 限制仍然生效。

### 从哪里继续

- **模型响应已保存**　直接继续处理当前批次。已经保存结果的调用会复用原始结果和 `call_id`，不会重新执行。尚未保存完整响应的模型请求可能再次发出。
- **工具状态为 `UNKNOWN`**　进程在工具开始后、结果提交前退出。请先检查工作区和外部系统，确认可以再次执行时才批准。拒绝后可告知模型已产生的效果。
- **运行环境有变化**　恢复时从配置文件和环境变量重新加载凭证并检查工作区、模型端点及工具定义。Bash 会话和内存变量无法恢复，MCP 会重新连接。已启动的 Docker 任务要求原容器仍在运行，原挂载仍然可用。使用 `--docker-keep false` 时，未完成任务保留容器供恢复，成功后再清理本次托管的容器。

[检查点模块](trae_agent/checkpoint/) 默认使用 `~/.trae-agent/coder/`，可用 `CODER_STATE_DIR` 指向私有的本地目录。`tasks.sqlite3` 保存原生模型历史、增量消息、工具及审批记录。`undone.json` 是启动时从数据库核对并重建的索引。成功任务会立即移出索引，超过 7 天没有状态更新的非活跃任务及其关联数据会在启动时清理。轨迹 JSON 仍供排查使用，恢复无需读取轨迹文件。

> **数据与权限边界**　配置快照排除访问凭证。任务原文、模型上下文、工具参数和输出按原文保存在本地，可能包含敏感内容。请保护整个状态目录。审批规则无法隔离已获授权的程序，尤其是脚本、外部服务和可写挂载。请先核对参数再批准。

### 运行测试

在已安装上述依赖的环境中，执行 `uv run --no-sync python -m unittest discover -s tests -v -b`。测试使用临时数据库和工作区、模拟模型响应及本地 MCP 子进程，无需模型密钥。Docker 调度测试使用模拟容器。

## 自动化评测

评测器通过独立子进程运行 Coder，支持按类别和用例筛选、模拟审批、注入中断、对照文件副作用并输出 JSON 和 Markdown 报告。运行方式见 [评测框架使用说明](docs/EVALUATION.md)，编写用例见 [JSONL 评测集规范](docs/EVALUATION_DATASET.md)。

## 上游与许可

原作 [Trae Agent](https://github.com/bytedance/trae-agent) 由字节跳动及其关联方开发并开源。Coder 的核心代码基于上游提交 [`e839e55`](https://github.com/bytedance/trae-agent/tree/e839e559ac61bdd0e057c375dd1dee391fee797d)。原始设计与实验结果见 Trae Research Team 等作者的[技术报告](https://arxiv.org/abs/2507.23370)。

本仓库保留上游 [MIT 许可证](LICENSE) 及原始版权声明。

> Copyright 2025 ByteDance Ltd. and/or its affiliates

部分工具保留了 Anthropic 的版权声明，详见 [bash_tool.py](trae_agent/tools/bash_tool.py) 和 [edit_tool.py](trae_agent/tools/edit_tool.py)。[测试补丁过滤函数](trae_agent/agent/trae_agent.py) 源自 [Aider SWE-bench](https://github.com/Aider-AI/aider-swe-bench/blob/6e98cd6c3b2cbcba12976d6ae1b07f847480cb74/tests.py#L45)，保留原作者的 Apache-2.0 许可声明。
