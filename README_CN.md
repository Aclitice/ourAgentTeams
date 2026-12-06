# ourAgentTeams

**0.2** · [个人助理、Worker 横评与上线验收指南](docs/evidence-release.md) · 新命令：`ouragentteams eval --help`

My blog : [https://aclitice.com](https://aclitice.com)

在终端里**拉起一支本地 AI 小队 ！**  
[English](README.md) | **中文**

---

## 这是什么

**ourAgentTeams** 面向**多步骤、可拆解的工作**：你用自然语言说一次目标；它负责**拆任务、选模型、跟进度、给最终稿**，你不必为每一步反复写提示词。

编排逻辑跑在本机；**Leader、Worker、Rubric Author 和 Judge** 共用可配置的 Ollama、OpenAI 兼容和 LiteLLM 模型接口。可以**全本地**；需要时再**接入云 API** 作为“强力工人”。调度逻辑在本地；只有在你配置 API 工人时，才会把内容发到外部（并可配合脱敏降低泄露风险）。

---

## 能做什么

- **写代码、写文档、改设计** — 从需求到多段产出，再整合成可交付物  
- **研究类问题** — 分步分析、对比、成文（可结合历史任务检索）  
- **日常问答** — **Single 模式**下每条消息会路由到较合适的本机模型；**Team 模式**适合你想先**商量计划、再让整队执行**的大任务  
- **控成本** — 本地免费模型 + 按需付费 API；预算在配置里可调

---

## 你会得到什么

- **交互式终端** — 默认进入会话（Single / Team 模式）；也支持**一句话任务**的 `ask`
- **隐私辅助** — 外发前可扫描常见敏感信息  
- **模型记忆与报告** — 子任务质量与成本，便于判断哪些云模型还值得用  
- **工具与 RAG** — 工作流里可接本地工具与**历史任务检索**（按环境开启）

---

## 环境要求


|            |                                                                           |
| ---------- | ------------------------------------------------------------------------- |
| **Ollama** | 本机安装并运行；至少 `ollama pull` 与 `config/config.yaml` 里 `leader.model` 一致（或改配置） |
| **Python** | 3.11+                                                                     |


---

## 安装并建立自己的团队

需要 Python 3.11+ 和运行中的模型服务。一个模型就能开始，不要求下载固定型号。
以下安装开发分支，尚未作为稳定版发布：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install "git+https://github.com/Aclitice/ourAgentTeams.git@feature/evidence-driven-team"
export OURAGENTTEAMS_LOCAL_ONLY=1
ouragentteams init
ouragentteams doctor --infer
ouragentteams ask "用三句话介绍你能做的事"
```

`init` 会列出服务中的模型，选择 Leader 并添加 Worker；不会下载模型或默默覆盖配置。
安装版默认保存到 `~/.ouragentteams`，设置 `OURAGENTTEAMS_HOME` 可隔离不同团队。
源码开发用 `pip install -e .`，建议另设 `OURAGENTTEAMS_HOME` 避免修改仓库示例配置。
Windows 使用 `.venv\Scripts\Activate.ps1` 激活，环境变量写作 `$env:NAME="value"`。

基础安装不包含模型权重、LiteLLM、Chroma、Presidio，日常本地任务无需安装这些扩展。
见[新用户安装、模型接入与第一个文件任务](docs/getting-started.md)，以及[目标循环、验收与恢复](docs/goal-execution.md)。

---

## 怎么用

安装 `ouragentteams` 命令后（在安装了 `pip install -e .` 的同一 Python 环境）：

### 第 1 步：检查环境并提交任务

```bash
export OURAGENTTEAMS_LOCAL_ONLY=1
ouragentteams status
ouragentteams config verify --infer
ouragentteams ask "读取 facts.txt，生成中文更新说明" --workspace . --draft release.md
```

`ask` 自动判断回答、澄清、委派或团队执行；多轮澄清使用 `chat`。文件交付展示磁盘实物，已有文件保留并生成 `.v2` 新版本。会话内用 `/workspace PATH`、`/draft FILE` 指定下一次交付，`/status` 检查当前范围。

### 第 2 步：启动交互会话

```bash
ouragentteams
```

- **Single（默认）**：常规对话；Leader 会为每条输入路由到较合适的模型。  
- **Team**：输入 `/team <任务>`，先定计划，再多工人协作执行。  
- 会话内常用：`/help`、`/mode`、`/clear`、`/exit`。

等价命令：

```bash
ouragentteams chat
```

### 第 3 步：明确执行团队任务

```bash
ouragentteams start "用自然语言描述你的任务"
```

适合脚本、自动化、非 TTY 环境。

### 第 3 步：管理 Leader 模型

查看本机 Ollama 已拉取模型：

```bash
ouragentteams leader list
```

切换 Leader 并持久化到配置：

```bash
ouragentteams leader use qwen3.5:4b
```

`switch` 方式（必须明确持久化；会话内使用 `/leader MODEL`）：

```bash
ouragentteams leader switch --model qwen3.5:4b --persist
```

### 第 4 步：管理 Worker（增删改查）

查看 worker 列表：

```bash
ouragentteams config list-workers
```

添加本地 worker：

```bash
ouragentteams config add-worker --model gemma4:e2b --local
```

添加云端 API worker：

```bash
ouragentteams config add-worker --model gpt-4o --key-env OPENAI_API_KEY --strengths "coding,analysis"
```

删除 worker：

```bash
ouragentteams config remove-worker --model gpt-4o
```

修改已有部署：`ouragentteams config update-worker gemma4:e2b --detect-revision --strengths writing`。版本变化后旧分数不适用于新部署。

连通性自检（Leader + 全部 workers）：

```bash
ouragentteams config verify
```

### 第 5 步：常用运维命令

```bash
ouragentteams reload    # 重新加载 config.yaml
ouragentteams report    # 模型表现汇总
ouragentteams --help    # 查看全部命令
```

---

## 目录速览


| 路径                   | 作用                |
| -------------------- | ----------------- |
| `config/config.yaml` | Leader、工人、预算、隐私等  |
| `data/`              | 会话、历史、向量库等（运行中生成） |
| `DEVELOPER_GUIDE.md` | 开发者详述与扩展说明        |


---

## 测试

```bash
pip install pytest
pytest -q
```

---

## 许可证

[MIT](LICENSE) — 见仓库根目录 `LICENSE` 文件。
## 持续目标任务

`start` 和委派/团队任务现支持目标验收、有限修订和中断恢复。详见 [目标执行指南](docs/goal-execution.md)，包括可复现示例、预算、澄清和文件恢复边界。
