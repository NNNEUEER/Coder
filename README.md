# Trae Agent

[![arXiv:2507.23370](https://img.shields.io/badge/TechReport-arXiv%3A2507.23370-b31a1b)](https://arxiv.org/abs/2507.23370)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/) [![许可证：MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![提交前检查](https://github.com/bytedance/trae-agent/actions/workflows/pre-commit.yml/badge.svg)](https://github.com/bytedance/trae-agent/actions/workflows/pre-commit.yml)
[![单元测试](https://github.com/bytedance/trae-agent/actions/workflows/unit-test.yml/badge.svg)](https://github.com/bytedance/trae-agent/actions/workflows/unit-test.yml)
[![Discord](https://img.shields.io/discord/1320998163615846420?label=Join%20Discord&color=7289DA)](https://discord.gg/VwaQ4ZBHvC)

**Trae Agent** 是一个基于大语言模型（LLM）的软件工程智能体，适用于各类软件开发任务。它通过命令行界面接收自然语言指令，调用多种工具和模型服务来完成复杂的软件工程流程。

技术细节请参阅[项目技术报告](https://arxiv.org/abs/2507.23370)。

Trae Agent 上游项目仍在积极开发中。相关资料见上游的[项目路线图](https://github.com/bytedance/trae-agent/blob/main/docs/roadmap.md)和[贡献指南](https://github.com/bytedance/trae-agent/blob/main/CONTRIBUTING.md)。

Trae Agent 的命令行智能体采用透明、模块化的架构，研究人员和开发者可以方便地修改、扩展和分析各个组件，用于**研究 AI 智能体架构、开展消融实验和开发新的智能体能力**。这种**面向研究的设计**让学术界和开源社区都能参与改进，并基于现有框架探索新的智能体应用。

## ✨ 功能特性

- 🌊 **Lakeview** 为智能体的各个执行步骤生成简短摘要。
- 🤖 **多模型支持**涵盖 OpenAI、Anthropic、Doubao、Azure、OpenRouter、Ollama 和 Google Gemini 的 API。
- 🛠️ **工具生态**提供文件编辑、Bash 命令执行和顺序思考等工具。
- 🎯 **交互模式**通过对话界面支持迭代开发。
- 📊 **轨迹记录**详细保存智能体的操作，便于调试和分析。
- ⚙️ **灵活配置**采用 YAML，并支持环境变量。
- 🚀 **便捷安装**支持使用 pip 安装。

## 🚀 安装

### 环境要求
- UV (https://docs.astral.sh/uv/)
- 所选模型服务的 API 密钥，例如 OpenAI、Anthropic、Google Gemini 或 OpenRouter。

### 安装步骤

在本仓库根目录运行以下命令。`evaluation` 依赖组提供了 CLI 启动时导入的 `docker` 和 `pexpect`。

```sh
uv sync --locked --no-dev --extra evaluation
uv run --no-sync trae-cli --help
```

<a name="configuration"></a>
## ⚙️ 配置

### YAML 配置（推荐）

1. 复制示例配置文件。
   ```bash
   cp trae_config.yaml.example trae_config.yaml
   ```

2. 编辑 `trae_config.yaml`，填写你的 API 凭据和所需配置。

```yaml
agents:
  trae_agent:
    enable_lakeview: true
    model: trae_agent_model  # Trae Agent 使用的模型配置名称
    max_steps: 200  # 智能体允许执行的最大步数
    tools:  # Trae Agent 可用的工具
      - bash
      - str_replace_based_edit_tool
      - sequentialthinking
      - task_done

model_providers:  # 模型服务商配置
  anthropic:
    api_key: your_anthropic_api_key
    provider: anthropic
  openai:
    api_key: your_openai_api_key
    provider: openai

models:
  trae_agent_model:
    model_provider: anthropic
    model: claude-sonnet-4-20250514
    max_tokens: 4096
    temperature: 0.5
```

Git 会忽略 `trae_config.yaml`，以保护其中的 API 密钥。

### 自定义 API 基础地址
如需使用自定义 API 地址，在 `provider` 后添加 `base_url` 字段，写法如下。

```
openai:
    api_key: your_openrouter_api_key
    provider: openai
    base_url: https://openrouter.ai/api/v1
```
字段缩进只使用空格，制表符（`\t`）会导致格式错误。

### 通过环境变量配置

也可以通过环境变量配置 API 密钥，并将这些变量保存到 `.env` 文件中。

```bash
export OPENAI_API_KEY="your-openai-api-key"
export OPENAI_BASE_URL="your-openai-base-url"
export ANTHROPIC_API_KEY="your-anthropic-api-key"
export ANTHROPIC_BASE_URL="your-anthropic-base-url"
export GOOGLE_API_KEY="your-google-api-key"
export GOOGLE_BASE_URL="your-google-base-url"
export OPENROUTER_API_KEY="your-openrouter-api-key"
export OPENROUTER_BASE_URL="https://openrouter.ai/api/v1"
export DOUBAO_API_KEY="your-doubao-api-key"
export DOUBAO_BASE_URL="https://ark.cn-beijing.volces.com/api/v3/"
```

### MCP 服务（可选）

要启用模型上下文协议（MCP）服务，请在配置文件中添加 `mcp_servers` 配置段。

```yaml
mcp_servers:
  playwright:
    command: npx
    args:
      - "@playwright/mcp@0.0.27"
```

配置优先级从高到低依次为命令行参数、配置文件、环境变量、默认值。

如果仍在使用旧版 JSON 格式，请参阅[旧版配置说明](docs/legacy_config.md)。建议迁移到 YAML。

## 📖 使用方法

### 基本命令

```bash
# 执行简单任务
trae-cli run "Create a hello world Python script"

# 查看配置
trae-cli show-config

# 启动交互模式
trae-cli interactive
```

### 各模型服务商的命令示例

```bash
# OpenAI
trae-cli run "Fix the bug in main.py" --provider openai --model gpt-4o

# Anthropic
trae-cli run "Add unit tests" --provider anthropic --model claude-sonnet-4-20250514

# Google Gemini
trae-cli run "Optimize this algorithm" --provider google --model gemini-2.5-flash

# OpenRouter（可访问多家模型服务商）
trae-cli run "Review this code" --provider openrouter --model "anthropic/claude-3-5-sonnet"
trae-cli run "Generate documentation" --provider openrouter --model "openai/gpt-4o"

# Doubao
trae-cli run "Refactor the database module" --provider doubao --model doubao-seed-1.6

# Ollama（本地模型）
trae-cli run "Comment this code" --provider ollama --model qwen3
```

### 高级选项

```bash
# 指定工作目录
trae-cli run "Add tests for utils module" --working-dir /path/to/project

# 保存执行轨迹
trae-cli run "Debug authentication" --trajectory-file debug_session.json

# 要求生成补丁
trae-cli run "Update API endpoints" --must-patch

# 使用自定义配置启动交互模式
trae-cli interactive --provider openai --model gpt-4o --max-steps 30
```

## Docker 模式命令
### 准备工作
运行前请确认当前环境已配置好 Docker。

### 命令示例
```bash
# 指定 Docker 镜像，在新建容器中运行任务
trae-cli run "Add tests for utils module" --docker-image python:3.11

# 指定 Docker 镜像，在新建容器中挂载工作目录并运行任务
trae-cli run "write a script to print helloworld" --docker-image python:3.12 --working-dir test_workdir/

# 按 ID 连接已有容器（使用 --docker-container-id 时不能指定 --working-dir）
trae-cli run "Update API endpoints" --docker-container-id 91998a56056c

# 指定 Dockerfile 的绝对路径以构建运行环境
trae-cli run "Debug authentication" --dockerfile-path test_workspace/Dockerfile

# 从指定路径加载本地 Docker 镜像文件（tar 归档）
trae-cli run "Fix the bug in main.py" --docker-image-file test_workspace/trae_agent_custom.tar

# 任务完成后删除 Docker 容器（默认保留）
trae-cli run "Add tests for utils module" --docker-image python:3.11 --docker-keep false
```

### 交互模式命令

进入交互模式后，可以直接输入任务描述来执行任务，也可以使用以下命令。

- `status` 显示智能体信息。
- `help` 显示可用命令。
- `clear` 清屏。
- `exit` 或 `quit` 结束会话。

## 🛠️ 高级功能

### 可用工具

Trae Agent 提供用于软件工程任务的工具，包括文件编辑、Bash 命令执行、结构化思考和任务完成标记。有关各工具的用途和能力，请参阅[工具文档](docs/tools.md)。

### 执行轨迹记录

Trae Agent 会自动记录详细的执行轨迹，便于调试和分析。你可以使用默认文件路径，也可以自行指定。

```bash
# 自动生成轨迹文件
trae-cli run "Debug the authentication module"
# 保存到 trajectories/trajectory_YYYYMMDD_HHMMSS.json

# 自定义轨迹文件
trae-cli run "Optimize database queries" --trajectory-file optimization_debug.json
```

轨迹文件包含模型交互、智能体执行步骤、工具调用和运行元数据。更多细节请参阅[执行轨迹记录文档](docs/TRAJECTORY_RECORDING.md)。

## 🔧 开发

### 参与贡献

如需向上游项目提交改动，请阅读[贡献指南](https://github.com/bytedance/trae-agent/blob/main/CONTRIBUTING.md)。

### 常见问题排查

**导入模块失败**
```bash
PYTHONPATH=. trae-cli run "your task"
```

**API 密钥有误**
```bash
# 检查 API 密钥
echo $OPENAI_API_KEY
trae-cli show-config
```

**找不到命令**
```bash
uv run trae-cli run "your task"
```

**权限错误**
```bash
chmod +x /path/to/your/project
```

## 📄 许可证

本项目采用 MIT 许可证，详情请参阅 [LICENSE](LICENSE)。

## ✍️ 引用

```bibtex
@article{traeresearchteam2025traeagent,
      title={Trae Agent: An LLM-based Agent for Software Engineering with Test-time Scaling},
      author={Trae Research Team and Pengfei Gao and Zhao Tian and Xiangxin Meng and Xinchen Wang and Ruida Hu and Yuanan Xiao and Yizhou Liu and Zhao Zhang and Junjie Chen and Cuiyun Gao and Yun Lin and Yingfei Xiong and Chao Peng and Xia Liu},
      year={2025},
      eprint={2507.23370},
      archivePrefix={arXiv},
      primaryClass={cs.SE},
      url={https://arxiv.org/abs/2507.23370},
}
```

## 🙏 致谢

感谢 Anthropic 开发 [anthropic-quickstart](https://github.com/anthropics/anthropic-quickstarts) 项目，为 Trae Agent 的工具生态提供了参考。
