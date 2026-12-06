# 新用户实操：从安装到第一份真实交付

适用于功能分支 `feature/evidence-driven-team` 的 0.3.0 开发版本。按第 1～5 步操作即可用本机模型完成一份真实文件；第 6 步再扩展队伍或接入 API。

**当前只准备了 PyPI 发布，尚未上传 0.3.0。请使用下面的 GitHub 安装命令；直接 `pip install ouragentteams` 不能保证获得本指南的功能。** 不需要手动克隆仓库，不需要 Docker 或 npm。

## 1. 安装程序

准备 [Python 3.11 或更高版本](https://www.python.org/downloads/) 和 [Git](https://git-scm.com/downloads)。Git 用于从功能分支安装。以下虚拟环境方法不要求预先安装 pipx，也不会把依赖装进系统 Python。

### macOS / Linux：终端执行

```bash
python3 --version
git --version
mkdir -p "$HOME/ouragentteams-work"
cd "$HOME/ouragentteams-work"
python3 -m venv .venv
source .venv/bin/activate
```

确认第一条输出为 Python 3.11+；如果有多个 Python，使用符合版本要求的解释器创建环境。Linux 若提示缺少 venv，请按系统提示安装对应 Python 的 venv 包。

### Windows：在“命令提示符”（cmd）执行

本指南 Windows 命令使用 **cmd，不是 PowerShell**，以免混用环境变量和激活语法。

```bat
py --version
git --version
mkdir "%USERPROFILE%\ouragentteams-work"
cd /d "%USERPROFILE%\ouragentteams-work"
py -m venv .venv
.venv\Scripts\activate.bat
```

`py --version` 必须是 3.11+。如果安装器只提供 `python` 命令，将上述两处 `py` 换成 `python`。虚拟环境使用方式参见 [Python 官方说明](https://docs.python.org/3/library/venv.html)。

### 激活后，三个系统执行相同命令

```text
python -m pip install --upgrade pip
python -m pip install "git+https://github.com/Aclitice/ourAgentTeams.git@feature/evidence-driven-team"
ouragentteams --version
```

本指南对应版本应显示 `0.3.0`。如果 `init` 没有后文的选项，检查是否用了旧环境或旧包。

已有 pipx 的用户也可用下面两条命令代替虚拟环境安装；后续无需激活 `.venv`：

```text
pipx install "git+https://github.com/Aclitice/ourAgentTeams.git@feature/evidence-driven-team"
ouragentteams --version
```

安装后希望全程用页面？运行 `ouragentteams web`，按 [图形工作台指南](web-workbench.md) 完成后续步骤。下文保留 CLI 操作方式。

## 2. 准备本机模型

先安装并打开 [Ollama](https://ollama.com/download)，然后执行：

```text
ollama --version
ollama pull qwen3.5:4b
ollama list
```

在列表中看到 `qwen3.5:4b` 后再继续。下载需要网络和磁盘空间；模型运行还需要足够内存。本项目的真实示例已在此模型上通过，不代表任意模型都能可靠规划任务。

如果提示无法连接 Ollama，先打开 Ollama 应用；若服务仍未启动，在**另一个终端**运行 `ollama serve` 并保持窗口打开。已有服务时不需要重复启动。安装及服务操作见 [Ollama 官方快速开始](https://docs.ollama.com/quickstart)。

为了明确只使用本机模型，在操作 ouragentteams 的终端设置：

macOS / Linux：

```bash
export OURAGENTTEAMS_LOCAL_ONLY=1
```

Windows cmd：

```bat
set OURAGENTTEAMS_LOCAL_ONLY=1
```

已经有自己的 Ollama 模型？保留它，在下一步用 `--model` 指定 `ollama list` 中的完整名字；无需下载 Qwen。已有兼容服务或云 API 的用户可以跳到第 6 步的对应接入路径，初始化成功后返回第 4～5 步。

## 3. 初始化，让程序自己完成一次验证

```text
ouragentteams init
```

程序会依次：检查环境 → 发现本机服务与模型 → 推荐团队 → 验证真实生成 → 读取样例材料、写文件、执行验收。

如果只有一个服务且安装了推荐模型，接受默认模型并确认“保存配置并运行真实文件示例”即可。发现多个服务时先选择服务编号。希望自动接受推荐可用 `ouragentteams init --yes`。

明确使用自己的模型时，**在首次初始化时**执行：

```text
ouragentteams init --provider ollama --model YOUR_MODEL_ID
```

将 `YOUR_MODEL_ID` 替换成 `ollama list` 中的完整名字，如 `qwen3.5:4b`。不要把占位符原样执行。

看到“初始化完成：你的团队已成功交付并通过验收”，并拿到实际示例文件路径，才算完成。初始化不只是保存配置，也不会静默下载模型。小模型在较慢机器上可能需要数分钟；失败原因会保留。

- 中断了：再次 `ouragentteams init`，继续已保存的示例会话。
- 需要你补充信息：`ouragentteams init --answer "这里填写对问题的回答"`。
- 推理太慢：`ouragentteams init --timeout 300`，保存新的单次生成超时。
- 排除失败原因后重新尝试：`ouragentteams init --recheck`，明确开启新样例，旧文件保留。
- 已成功再运行 `init`：核对模型版本与原文件，不重复生成。

已有团队不能靠再次 `init --model ...` 悄悄替换。增加模型用第 6 步的 `config add-worker`；整体替换可用 `init --force --provider ollama --model YOUR_MODEL_ID`，它会备份旧 YAML 并替换模型名单。

## 4. 查看你的助理队伍

```text
ouragentteams config list-workers
ouragentteams status
ouragentteams doctor
```

先用 **一个模型承担多个角色** 就能工作，不需要先下载五个模型。Leader 负责判断、规划和验收；执行步骤按操作选择角色和 Worker。

| 角色 | 工作 | 文件工具范围 |
| --- | --- | --- |
| assistant | 日常回答 | 无 |
| researcher | 从材料提取事实 | 读取授权工作区 |
| writer | 撰写文本 | 无直接写文件工具 |
| repo | 阅读仓库历史 | 读取文件、查看 Git 提交 |
| editor | 生成实际草稿 | 读取文件、写入指定草稿 |

`doctor` 成功表示已执行的连接检查通过；加 `--infer --timeout 180` 才会额外实际生成。初始化已做过真实任务，不必每次聊天前重复生成诊断。

模型名单在 `~/.ouragentteams/config/config.yaml`，角色提示和操作映射在 `~/.ouragentteams/config/agents.json`。Windows 的 `~` 指用户目录。可以稍后编辑角色提示；第一次使用不需要手写这些文件。

增加 Worker 是增加候选，不保证每次都调用所有模型。`strengths` 是你提供的能力标签，不是评分；项目、具体操作、部署版本上的已发布评测证据才是可靠性依据。首次没有能力快照时会明确显示尚未评测；初始化样例不会伪造能力分数。

## 5. 完成自己的第一个真实文件任务

这个任务将两条事实整理成中文更新日志。材料由你提供，模型真实读取、生成并保存；不是只在聊天里声称“文件已生成”。请在一个新的目录操作。

### 5.1 创建材料与验收条件

以下命令在激活后的 macOS/Linux 终端和 Windows cmd 均可使用。第一条会拒绝覆盖已有同名目录；如已存在，请换个新目录名。

```text
python -c "from pathlib import Path; Path('first-task').mkdir()"
cd first-task
python -c "from pathlib import Path; Path('facts.txt').write_text('abc123: 修复预算重复预留。\ndef456: 新增项目偏好隔离。\n', encoding='utf-8')"
python -c "import json; from pathlib import Path; Path('acceptance.json').write_text(json.dumps({'checks':[{'kind':'contains','value':'abc123'},{'kind':'contains','value':'def456'},{'kind':'max_lines','value':6}],'criteria':['Only use the two facts in facts.txt; preserve both commit IDs and write Chinese release notes.']}, indent=2), encoding='utf-8')"
```

这里的 `checks` 检查文件内容包含两个提交号且不超过六行；`criteria` 让模型检查是否忠于材料。JSON 文件使用 ASCII 条目以便在不同系统默认编码下读取。将来可以改材料与验收条件，但要一起改，避免要求互相矛盾。

### 5.2 提交目标

在刚进入的 `first-task` 目录执行这一整行：

```text
ouragentteams start "读取 facts.txt，将两条简洁中文发布说明保存到 release.md，保留对应提交号，只使用材料中的事实。" --workspace . --draft release.md --acceptance acceptance.json --max-rounds 2 --max-calls 40 --max-seconds 600 --no-watchdog
```

`--workspace .` 授权读取当前目录；`--draft release.md` 授权创建这一份草稿；`--acceptance` 指定交付要求。示例最多执行两轮、40 次目标调用、10 分钟。`--no-watchdog` 让首次体验只运行当前终端中的任务，不另启监护进程，检查点与手动恢复仍可用。

等待终端输出：

- “目标验收 … 通过”；
- 会话状态 `delivered`；
- 已核验的文件路径。

### 5.3 打开交付物，查看过程

```text
python -c "from pathlib import Path; print(Path('release.md').read_text(encoding='utf-8'))"
ouragentteams sessions list
```

文件应包含与下面含义一致的两条说明，具体排版由模型生成：

```markdown
- abc123：修复预算重复预留。
- def456：新增项目偏好隔离。
```

重复任务不会覆盖旧草稿，可能创建 `release.v2.md` 等新文件；此时按终端最终路径打开，不要误看旧文件。

复制列表中的真实会话 ID，替换下面的 `SESSION_ID`，可查看步骤、调用、产物和验收记录：

```text
ouragentteams sessions show SESSION_ID
```

如果中途按 Ctrl+C 或退出了终端，先重新激活同一安装环境，再恢复对应会话：

```text
ouragentteams resume SESSION_ID
```

需要澄清时：

```text
ouragentteams resume SESSION_ID --answer "这里填写系统所问的缺失信息"
```

`waiting_input`、`blocked`、`budget_exhausted` 都不是交付成功；看记录中的原因后处理。恢复不会自动获得新预算，也不会绕过已发布的写入质量门槛。`resume latest` 也可使用，但做过初始化或多个任务时，指定 ID 更明确。

## 6. 再扩展：接入自己的模型与角色分工

下面路径按需要选择，不必全做。先保留已经通过第 5 步的配置。

### A. 加一个本机 Worker

以下是可执行的注册示例；Gemma 在本项目的复杂规划验收中曾失败，因此这里只作为可选写作候选，保留 Qwen 为 Leader。标签不代表它已通过你的写作评测。

```text
ollama pull gemma4:e2b
ouragentteams config add-worker --local --provider ollama --base-url http://127.0.0.1:11434 --model gemma4:e2b --roles writer --strengths writing,creative
ouragentteams config update-worker gemma4:e2b --detect-revision
ouragentteams config list-workers
ouragentteams doctor --infer --timeout 180
```

也可将模型名替换成自己已经安装的模型。`--roles writer` 将它限制为文本写作候选；有文件写入需求的步骤仍由具备 editor 角色的候选执行。不要仅因为连接成功就认定新 Worker 更可靠。

已注册模型不要重复 add，用 `config update-worker MODEL ...`。切换 Leader 必须先注册，再执行 `ouragentteams leader use MODEL`，然后 `ouragentteams init --recheck` 实测整个团队。

新角色可在 `agents.json` 中添加提示、已有工具以及 operation 映射；使用 [模型与角色配置参考](getting-started.md#团队证据与可扩展接口)。自定义角色不能凭配置获得任意系统命令权限。能力评测与发布按 [证据指南](evidence-release.md) 进行。

### B. 本机 OpenAI 兼容服务

如果已经有支持 `/models` 和 `/chat/completions` 的服务，首次初始化时用它给出的 base URL 与准确模型 ID：

```text
ouragentteams init --provider openai-compatible --base-url http://127.0.0.1:1234/v1 --model YOUR_MODEL_ID
```

`1234` 是地址示例，必须换成服务实际监听端口，`YOUR_MODEL_ID` 也要替换。已有团队要加入该模型，改用：

```text
ouragentteams config add-worker --local --provider openai-compatible --base-url http://127.0.0.1:1234/v1 --model YOUR_MODEL_ID --roles writer --strengths writing
ouragentteams doctor --infer --timeout 180
```

当前每个 Worker 的 model ID 必须唯一，不能把同一 ID 的另一个端点重复注册。当前没有统一的远端权重版本发现；后端换权重时请 `config update-worker MODEL --revision YOUR_NEW_REVISION` 并重新评测。

若使用 Ollama 的兼容接口，可用已验证的这一行，作为原生初始化的替代方案：

```text
ouragentteams init --provider openai-compatible --base-url http://127.0.0.1:11434/v1 --model qwen3.5:4b --reasoning-effort none --timeout 180
```

其他后端不一定支持 `reasoning-effort`。不支持原生 JSON Schema 时可以加 `--no-structured-output`，但仍须通过响应解析与真实任务验收。协议兼容不等于该模型已验证能完成规划。

### C. 远端 API 或局域网模型

先准备服务商提供的模型 ID、base URL、API key、输入和输出单价。非回环地址，包括局域网机器，都按远端配置。调用可能计费；配置只保存凭据环境变量名。

macOS / Linux，在当前终端设置：

```bash
unset OURAGENTTEAMS_LOCAL_ONLY
export MY_MODEL_API_KEY="替换成你自己的密钥"
```

Windows cmd：

```bat
set OURAGENTTEAMS_LOCAL_ONLY=
set MY_MODEL_API_KEY=替换成你自己的密钥
```

下面所有大写占位符都要替换。价格单位为 **USD / 百万 token**，必须填写真实数值；仅明确免费的自建服务才填 `0`。不要把带密钥的终端记录或配置发到仓库。

已有本机队伍，追加一个 API Worker：

```text
ouragentteams config add-worker --provider openai-compatible --base-url https://YOUR_SERVER/v1 --model YOUR_MODEL_ID --key-env MY_MODEL_API_KEY --price-input INPUT_PRICE --price-output OUTPUT_PRICE --roles writer --strengths writing
ouragentteams doctor --infer --timeout 180
```

没有本机模型、想全部使用 API，则在**首次初始化**时运行：

```text
ouragentteams init --remote --provider openai-compatible --base-url https://YOUR_SERVER/v1 --model YOUR_MODEL_ID --key-env MY_MODEL_API_KEY --price-input INPUT_PRICE --price-output OUTPUT_PRICE
```

这会运行真实初始化交付，诊断和任务都可能产生费用。免费免鉴权自建服务可省略 `--key-env`。如果设置了 strict 隐私模式，取消 LOCAL_ONLY 仍不足以允许远端，请查看自己的策略。可以先在 `config.yaml` 中调整 `cost.monthly_budget_usd`；新团队若要在第一次生成前设置预算，先在上面的 init 命令增加 `--configure-only`，编辑后执行 `ouragentteams init`。

只注册 API Worker 不会自动切换 Leader。需要 API Leader 时，执行 `ouragentteams leader use YOUR_MODEL_ID`，再 `ouragentteams init --recheck`。远端服务必须支持模型列表；纯 OpenAI 兼容 HTTP 接口不需要安装 `[cloud]` 扩展。

## 7. 第二天怎么继续用

虚拟环境安装用户重新打开终端后，先恢复安装环境。

macOS / Linux：

```bash
cd "$HOME/ouragentteams-work"
source .venv/bin/activate
export OURAGENTTEAMS_LOCAL_ONLY=1
ouragentteams chat
```

Windows cmd：

```bat
cd /d "%USERPROFILE%\ouragentteams-work"
.venv\Scripts\activate.bat
set OURAGENTTEAMS_LOCAL_ONLY=1
ouragentteams chat
```

以上是本机模式；使用 API 的用户不要设置 LOCAL_ONLY，并在新终端重新提供凭据。保持 Ollama 或自己的模型服务运行。pipx 安装用户省略虚拟环境激活。

日常问答直接聊天；聊天内 `/help` 查看命令，`/exit` 退出。授权新文件任务时用 `/workspace 绝对目录` 和 `/draft 文件名`，再交代需求；需要明确验收和轮次限制的任务继续使用第 5 步的 `start`。不需要每天重新 init。

默认配置和会话在 `~/.ouragentteams`，交付文件在你指定的工作区。`doctor --json` 可查看实际数据路径。需要另一套完全独立的队伍时，在启动前设置 `OURAGENTTEAMS_HOME` 为另一目录，再 init；每次使用都保持该变量一致，否则会回到默认队伍。

更新当前功能分支安装，在已激活的环境执行：

```text
python -m pip install --upgrade "git+https://github.com/Aclitice/ourAgentTeams.git@feature/evidence-driven-team"
ouragentteams init
```

pipx 安装用 `pipx upgrade ouragentteams`。未来确认 PyPI 0.3.0 已正式发布后，新用户才可改为 `pipx install "ouragentteams>=0.3.0"`。

## 遇到问题时

| 看到什么 | 下一步 |
| --- | --- |
| 找不到 ouragentteams | 激活安装时的 venv；pipx 用户检查其命令目录是否在 PATH |
| SERVICE_UNREACHABLE | 启动服务，检查地址；本机 Ollama 用 `ollama list` 检查 |
| MODEL_MISSING | 下载模型，或改为服务返回的准确模型 ID |
| DISCOVERY_TIMEOUT | 检查服务地址/响应，再增加诊断 `--timeout` |
| INFERENCE_TIMEOUT | 换更小模型或 `init --timeout 300`；doctor 的超时只作用于那次诊断 |
| HTTP 401 / credential_missing | 在当前终端设置与 key_env 同名的环境变量 |
| HTTP 404 | 核对 base URL、`/v1` 和服务的模型列表接口 |
| structured_output_invalid | 检查后端支持；必要时禁用原生结构化输出后重新验证 |
| policy_blocked / 无合格写入 Worker | 查看隐私、预算和当前项目已发布能力快照；不要把它当作交付成功 |
| 已有团队配置 | 直接 init 继续；追加模型用 add-worker；整体替换才用 --force |

本指南主流程已在 macOS + 本机 Ollama 上实测。Linux/macOS/Windows 的安装冒烟 CI 已通过，但 Windows/Linux 的真实模型任务、付费云服务尚未逐一实测。详细结果见 [首次使用验收记录](validation-first-run-2026-12-06.md)。

2026-12-06 已用独立安装的 0.3.0、空数据目录逐条执行本文主流程：`init --yes` 96.47 秒通过，第 5 步真实任务 73.04 秒交付，包含两个提交号的文件通过验收。耗时只是本次记录；本轮复核没有重新联网安装或调用付费 API。[本指南命令与产物验收记录](validation/guide-2026-12-06.json)。
