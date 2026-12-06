# ourAgentTeams

**0.3.0 Beta** · [新用户完整实操指南](docs/first-task.md) · [Worker 评测与能力证据](docs/evidence-release.md)

My blog : [https://aclitice.com](https://aclitice.com)

在终端里**拉起一支本地 AI 小队 ！**  
[English](README.md) | **中文**

---

## 这是什么

**ourAgentTeams** 面向**多步骤、可拆解的工作**：你用自然语言说一次目标；它负责**拆任务、选模型、跟进度、给最终稿**，你不必为每一步反复写提示词。

编排逻辑跑在本机；**Leader、Worker、Rubric Author 和 Judge** 共用可配置的 Ollama、OpenAI 兼容和 LiteLLM 模型接口。可以**全本地**；需要时再**接入云 API** 作为“强力工人”。调度逻辑在本地；外部调用需要显式配置远端模型（包括远端 Leader），并经过隐私和预算检查。

---

## 能做什么

- **写代码、写文档、改设计** — 从需求到多段产出，再整合成可交付物  
- **研究类问题** — 分步分析、对比、成文（可结合历史任务检索）  
- **日常问答** — **Single 模式**下每条消息会路由到较合适的已配置模型；**Team 模式**适合你想先**商量计划、再让整队执行**的大任务
- **控成本** — 本地免费模型 + 按需付费 API；预算在配置里可调

---

## 你会得到什么

- **交互式终端** — 默认进入会话（Single / Team 模式）；也支持**一句话任务**的 `ask`
- **隐私辅助** — 外发前可扫描常见敏感信息  
- **模型记忆与报告** — 子任务质量与成本，便于判断哪些云模型还值得用  
- **工具与 RAG** — 工作流里可接本地工具与**历史任务检索**（按环境开启）

---

## 本机图形工作台

安装功能分支后运行：

```bash
ouragentteams web
```

浏览器中完成初始化、模型和队伍配置、任务提交、进度查看、澄清、暂停恢复与文件验收。刷新页面不会取消后台任务；沿用 CLI 的配置、会话、预算和质量门槛。只监听本机，不需要 npm 或前端构建。

[图形工作台操作指南](docs/web-workbench.md) · 目前支持查看自动计划，拖拽编排尚未加入。

## 新用户从这里开始

**[完整实操指南：安装 → 接入模型 → 组建队伍 → 交付第一个文件](docs/first-task.md)**

指南包含 macOS/Linux 与 Windows cmd 命令、无需 pipx 的虚拟环境安装、Ollama/兼容 API 接入、示例材料创建、验收成功标志和中断恢复。第一次使用建议按指南第 1～5 步操作。

## 当前如何安装

当前是 **0.3.0 开发版本，尚未上传 PyPI**。从功能分支安装即可获得新流程；不要直接安装 PyPI 旧版后照本指南操作。

需要 Python 3.11+、Git，以及一个可用模型服务。本机示例使用 [Ollama](https://ollama.com/download)；也支持自己的 OpenAI 兼容服务和 API，并非必须安装 Ollama。模型权重不会随项目安装。

已安装 pipx 与 Ollama 的用户可执行：

```bash
pipx install "git+https://github.com/Aclitice/ourAgentTeams.git@feature/evidence-driven-team"
ouragentteams --version
ollama pull qwen3.5:4b
ouragentteams init
```

执行前先打开 Ollama 服务。没有 pipx？直接使用 [指南中的 Python 虚拟环境安装步骤](docs/first-task.md)。未来确认 PyPI 0.3.0 已发布后，才可使用 `pipx install "ouragentteams>=0.3.0"`。

`init` 会发现模型、推荐队伍、检查真实生成，并实际读取材料、写出文件、验收。只有成功交付才显示初始化完成并打印文件路径；默认先用一个模型承担多个角色，减少资源占用。它不会替你安装模型服务或下载权重。

## 从初始化到日常使用

1. 运行 `ouragentteams init`，接受推荐或选择自己的模型，等待真实示例验收成功。
2. 用 `ouragentteams config list-workers` 查看模型名单；Leader 负责规划，角色决定每个步骤的职责与工具。
3. 按 [实操指南第 5 步](docs/first-task.md#5-完成自己的第一个真实文件任务) 创建材料与验收文件，再运行带 `--workspace`、`--draft`、`--acceptance` 的 `start`。
4. 检查状态 `delivered` 和磁盘文件。之后用 `ouragentteams chat` 日常交流，需要第二个模型时按指南第 6 步注册 Worker。

```text
ouragentteams chat
ouragentteams ask "帮我整理一个每周复盘提纲"
ouragentteams sessions list
ouragentteams doctor
```

虚拟环境安装用户每次打开新终端都要先激活同一环境；模型服务也要保持运行。聊天内 `/help` 查看操作，`/workspace PATH` 和 `/draft FILE` 指定文件授权，`/exit` 退出。

初始化中断后再次 `init`；任务中断后 `resume SESSION_ID`，需要澄清时加 `--answer "补充信息"`。成功后的 init 会核验原文件而不重复生成；显式重测用 `init --recheck`。已有文件会保留，后续草稿可能生成 `.v2` 版本，以最终路径为准。

## 接入自己的队伍

- **本机 Ollama**：首次 `init --provider ollama --model YOUR_MODEL_ID`，使用已安装的完整模型名。
- **本机兼容服务**：指定 `--provider openai-compatible --base-url URL --model MODEL`。
- **API 或局域网服务**：初始化明确加 `--remote`，设置凭据环境变量、真实价格和预算；取消 LOCAL_ONLY 才允许远端调用。
- **增加 Worker**：用 `config add-worker`，可指定 `--roles` 和 `--strengths`；这些标签不等于已验证的能力评分。模型先注册，才能 `leader use MODEL`。

以上 MODEL/URL 等为占位符。[完整命令与分工示例](docs/first-task.md) · [模型、配置和工具参考](docs/getting-started.md)

## 拖拽工作流

在本机 Web 工作台拖放节点、连线依赖、选择 Worker，并设置节点与整体验收。模板按版本保存，复用已有引擎执行，画布展示真实进度并支持检查点恢复。[操作指南](docs/visual-workflows.md)。

## 目前验证到哪里

196 项离线回归通过；Linux/macOS/Windows 独立安装与容器 CI 已通过。本机 Ollama + qwen3.5:4b 已验证初始化、真实文件交付和中断恢复。Windows/Linux 的真实模型任务、付费云 API 尚未逐一实测。

这是 Beta：连接成功不代表任意任务都可靠。单次示例验证不会发布模型能力分数；路由证据按项目、操作、部署版本区分，写入仍受工具授权和已发布质量门槛约束。

[验收记录](docs/validation-workflows-2026-12-07.md) · [Worker 评测与证据发布](docs/evidence-release.md) · [目标循环与恢复](docs/goal-execution.md) · [PyPI 发布准备](docs/publishing.md)

---

## 目录速览

安装版的配置与数据默认位于 `~/.ouragentteams`；源码开发时默认位于仓库。设置 `OURAGENTTEAMS_HOME` 可指定独立目录。


| 路径                   | 作用                |
| -------------------- | ----------------- |
| `config/config.yaml` | Leader、工人、预算、隐私等  |
| `data/`              | 会话、历史、向量库等（运行中生成） |
| `DEVELOPER_GUIDE.md` | 开发者详述与扩展说明        |


---

## 开发者测试

在克隆的源码仓库和虚拟环境内执行：

```bash
python -m pip install ".[dev]"
python -m pytest -q
```

---

## 许可证

[MIT](LICENSE) — 见仓库根目录 `LICENSE` 文件。
## 持续目标任务

`start` 和委派/团队任务现支持目标验收、有限修订和中断恢复。详见 [目标执行指南](docs/goal-execution.md)，包括可复现示例、预算、澄清和文件恢复边界。
