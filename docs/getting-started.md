# 模型与配置参考

第一次使用请先阅读 **[从安装到第一份真实交付](first-task.md)**，其中包含按操作系统区分的安装步骤、模型接入、队伍分工和可复制的完整任务。本页保留参数、部署版本、隐私与扩展参考。

当前是功能分支的可用开发版本，面向每个用户独立安装、独立保存数据。不是多用户托管服务。
不包含模型权重；先启动你选用的模型服务器。Python 3.11+；首次安装依赖需要网络。

## 安装后只需 init

准备 Python 3.11+ 和运行中的模型服务。本机示例使用 Ollama；先用 `ollama list` 查看已安装模型。
没有模型时手动运行 `ollama pull qwen3.5:4b`。项目不静默安装模型服务或下载大体积权重。

0.3.0 发布后：

```bash
pipx install 'ouragentteams>=0.3.0'
ouragentteams init
```

也可以在虚拟环境里使用 `python -m pip install 'ouragentteams>=0.3.0'`。
发布前直接使用 `pipx install 'git+https://github.com/Aclitice/ourAgentTeams.git@feature/evidence-driven-team'`。
目前 PyPI 的旧版 0.1.0 不包含以下流程，不要忽略版本限制。

初始化按顺序完成四步：

1. 检查 Python、操作系统、数据目录权限，发现已知回环端口上的 Ollama 或 OpenAI 兼容服务。
2. 列出服务中的模型，推荐单模型起步团队；已验证的 Qwen 型号优先，未知部署明确标注待验证。
3. 检查连接、模型是否存在，并执行真实生成和 JSON 检查。
4. 在自己的数据目录中创建样例材料，运行真实目标循环，生成文件并核验文件凭据和验收条件。

成功后打印实际文件路径和验收记录，然后运行 `ouragentteams chat` 开始自己的任务。
首次直接运行 `ouragentteams` 也会进入初始化。默认使用 `~/.ouragentteams`；可提前设置
`OURAGENTTEAMS_HOME` 隔离团队。源码工作副本默认使用仓库自己的 config/data。

中断后再次 `init` 会恢复原示例会话；等待澄清时可 `init --answer "补充信息"`。
已成功时重新检查连接与文件，不再次生成；模型版本、角色配置、输入材料或文件变更会使旧验证不再适用。
预算耗尽或被阻断不会自动重置预算。排除原因后用 `init --recheck` 明确新建尝试，旧文件保留。
换模型用 `init --force --model MODEL`，旧 YAML 有备份，隐私和预算策略保留。

自动化可用 `init --yes` 自动采纳发现和推荐；没有模型时仍明确失败，不偷偷下载。
`init --configure-only --yes --model MODEL` 只生成配置，不表示就绪；适用于离线配置和 CI。
已有配置再运行 `init` 会接着验证，而不是拒绝用户继续。
`init --timeout 300` 会保存任务超时；`doctor --timeout` 只影响一次诊断。
初始化示例最多 2 轮、40 次目标调用、10 分钟，远端示例任务预算上限为 0.25 USD 或更低的用户预算。
连接诊断同样经过已有月度预算边界；以上上限不包含先行的短诊断请求。

Ollama 发现会记录实际 digest，不再需要新用户另跑 detect-revision。再次 init 会重新观察实际 digest，变化时更新部署记录并重新验证；人工 revision 标签保留并绑定到 digest。
软件版本和角色协议也进入首次验证指纹。兼容 API 无通用权重 digest，需主动维护 revision；重跑 init 可核验历史产物，但不能自动发现远端静默换权重。原能力分数不会自动继承。

### 实际文件交付

```bash
mkdir first-task
printf 'abc123: 修复预算重复预留。\ndef456: 新增项目偏好隔离。\n' > first-task/facts.txt
printf '{"checks":[{"kind":"contains","value":"abc123"},{"kind":"contains","value":"def456"},{"kind":"max_lines","value":6}]}' > first-task/acceptance.json
ouragentteams start "读取 facts.txt，把两条中文发布说明保存到 release.md；保留提交号，仅使用材料中的事实。" \
  --workspace "$PWD/first-task" --draft release.md \
  --acceptance first-task/acceptance.json --max-rounds 2 --max-seconds 600
cat first-task/release.md
ouragentteams sessions list
```

只有显式指定的工作区和草稿路径可供工具使用。验收检查磁盘文件，不以模型声称“已保存”为准。
若修订产生 `release.v2.md`，以命令显示的最终路径为准。中断后用 `resume SESSION`；
等待补充信息时用 `resume SESSION --answer "补充内容"` 或进入 `chat` 继续。
预算耗尽不会自动重置。模型质量不由安装诊断保证：任务仍可能澄清、阻断或验收失败。

## 使用 OpenAI 兼容服务

统一接口支持 Chat Completions 的 `/models` 和 `/chat/completions`，不依赖 OpenAI SDK。
服务的 base URL 通常以 `/v1` 结尾；也可以是服务商指定的其他路径。
以下例子使用 Ollama 提供的兼容端点；本次真实验收覆盖此实现，其他服务器需自行运行诊断：

```bash
export OURAGENTTEAMS_HOME="$HOME/.ouragentteams-compatible"
ouragentteams init --yes --provider openai-compatible \
  --base-url http://127.0.0.1:11434/v1 --model qwen3.5:4b --reasoning-effort none --timeout 180
```

Ollama 的兼容接口默认可能开启思考，耗尽阶段输出额度后只返回空内容；上例明确设置 `--reasoning-effort none`，和原生接口的非思考模式对齐。不同服务/模型支持的值不同，不会对所有后端默认发送此参数。[Ollama 官方协议说明](https://docs.ollama.com/api/openai-compatibility)。该参数也进入部署指纹。

`init --provider openai-compatible --base-url URL` 可选择其他本机服务；远端加 `--remote`。
默认发送 JSON Schema `response_format`。不支持原生结构化输出的服务器可在初始化时加
`--no-structured-output`，或 `config update-worker MODEL --no-structured-output`。
这会使用提示词获取 JSON；现有响应解析和验收仍会拒绝无效结果，并不保证小模型能完成复杂任务。
诊断成功只证明连通和样例 JSON 生成，不证明规划能力。本机 gemma4:e2b 在完整规划中连续生成了无效依赖，已被框架阻断；不建议仅凭 doctor 通过就选它作复杂任务的 Leader。
服务必须提供模型列表；缺少 `/models` 时当前诊断和启动检查会失败。

## 接入远端 API

非回环地址必须注册为远端，即使它是你局域网内的机器；这样所有角色都经过同一隐私和预算边界。
先在终端安全地设置自己的凭据环境变量。配置中只存环境变量名，不存密钥值。
使用远端模型前取消 `OURAGENTTEAMS_LOCAL_ONLY=1`；严格隐私模式同样禁止远端。
价格必须按服务当前收费填写，单位是美元/百万 token。自建免费服务可显式填写 0/0，未填写仍属未知成本；以下 1 和 2 只是配置示例，不是报价。

```bash
unset OURAGENTTEAMS_LOCAL_ONLY
ouragentteams init --yes --remote --provider openai-compatible \
  --base-url https://YOUR-SERVER/v1 --model YOUR-MODEL \
  --key-env MY_MODEL_API_KEY --price-input 1 --price-output 2
ouragentteams doctor                 # 模型列表检查，无付费生成
ouragentteams doctor --infer         # 明确发起真实调用，可能计费
```

已初始化的团队，用 `config add-worker --model ... --provider openai-compatible --base-url ...
--key-env ... --price-input ... --price-output ...` 添加远端 Worker，然后 `leader use MODEL` 可选为 Leader。
本地 Worker 用 `config add-worker --local --model ... --provider ... --base-url ...`。
`config update-worker MODEL --base-url ... --provider ... --revision ...` 会改变能力证据键。
每个注册部署目前需要唯一的 model ID；尚未支持同一个服务端 model ID 的多个独立别名。

其他云服务可安装 `python -m pip install 'ouragentteams[cloud] @ git+https://github.com/Aclitice/ourAgentTeams.git@feature/evidence-driven-team'`
并选择 `provider=litellm`，model 使用 LiteLLM 的提供商前缀格式。
LiteLLM 没有通用模型发现接口，未加 `--infer` 时显示 CONFIGURED，不表示已连通。

## 团队、证据与可扩展接口

`config/config.yaml` 配置模型部署；`leader.model` 引用部署，部署的 provider 是实际调用来源。
旧版只有本地 Leader 的配置仍可读取。`config/agents.json` 定义角色提示和操作映射，初始化会生成可编辑模板：
assistant、writer、researcher、repo、editor。角色决定工具范围，Worker 能力证据决定项目内谁适合做某种操作。
写工具仍须当前任务授权；没有发布快照时会明确显示冷启动状态，有快照后不合格 Worker 无法绕过门槛。
初始化不会生成虚假的能力分数；用 `eval` 导入自己的数据、冻结 rubric、评测与发布。

Leader、Worker、Rubric Author、Judge、回放都通过 `src.models.gateway.adapter`。
新增服务只需实现 `chat`、`ping`、`list_models`（以及可选 `chat_json`），在
`src.models.registry.PROVIDERS` 注册工厂；编排和评测逻辑不需要按模型修改。
端点、provider、revision、结构化输出设置进入部署指纹，操作/角色/工具协议仍分别进入证据键。

升级注意：本次新增指纹字段会使旧部署的证据键失效，不会自动继承旧分数。旧快照保留供审计，
已发布写入门槛的项目需要重新评测、发布新快照；单独回滚快照不会让旧指纹匹配新接口。
移除当前 Leader 前须先注册并选择另一个 Leader，避免留下不可启动的配置。

## 诊断、数据位置与可选组件

- `doctor --json` 输出可用于脚本；退出 0 表示配置和已执行检查通过，1 表示失败。每个模型明确列出 `inference_measured`。
- SERVICE_UNREACHABLE：服务没启动或地址错误；MODEL_MISSING：服务可达但缺模型。
- DISCOVERY_TIMEOUT / INFERENCE_TIMEOUT：分别表示发现模型和推理超时；小模型或增加相应超时。
- HTTP 401：检查 key_env；HTTP 404：检查路径；结构化输出失败：检查服务支持及模型输出。
- 回环请求绕过系统代理；不跟随重定向，避免本地请求被转发至外部服务。
- 安装版默认 `~/.ouragentteams`；源码版默认仓库目录。`OURAGENTTEAMS_HOME` 应在启动前设置。
- 配置已存在时 init 继续验证。明确使用 `--force` 才备份旧 YAML 并更新模型配置；角色、用户数据和隐私预算策略保留。
- 基础版使用正则隐私过滤，不能可靠识别人名等语义实体。`[privacy]` 扩展提供 Presidio，需另行安装其语言模型。
- `[rag]` 是可选检索扩展，可能下载嵌入模型；基础版不需要它。`OURAGENTTEAMS_DISABLE_RAG=1` 可显式禁用。
- `[cloud]` 仅 LiteLLM 需要；OpenAI 兼容 HTTP 接口无需此扩展。

Docker 镜像只包含基础包，模型服务和模型权重在镜像外。将 `/data` 挂载以保留团队配置和会话；
容器里的 localhost 指向容器自身。宿主机服务需可从容器访问的地址并按远端配置；若要保留强制本地模式，
应在与模型服务共享的网络命名空间运行。macOS Docker daemon 和其他后端未因 HTTP 协议一致而被视为实测通过。

例如容器访问可达的宿主机免费 Ollama（需要服务监听容器可访问的接口）：

```bash
docker compose run --rm app init --yes --remote --provider ollama \
  --base-url http://host.docker.internal:11434 --model qwen3.5:4b --price-input 0 --price-output 0
docker compose run --rm app doctor --infer
```

此模式经过网络远端边界，不能同时开启强制本地模式。Compose 使用独立的 `assistant-home` 卷，
不会自动挂载仓库示例配置或个人工作目录。
