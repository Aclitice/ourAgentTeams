# ourAgentTeams 0.2 · 个人版运行与验收

首版目标是单用户、本地优先的终端助理。默认读取源码检出目录中的 config 与 data；安装 wheel 后默认使用 ~/.ouragentteams。OURAGENTTEAMS_HOME 可以指定独立状态目录，首次加载配置会创建可编辑模板。旧版任务数据库和模型档案保留，新执行记录和离线画像进入 data/evidence.sqlite3。旧的全局评分不视为场景横评。

## 安装与注册

使用 Python 3.11+。源码安装可运行 `python -m pip install -r requirements-release.txt` 和 `python -m pip install -e .`。发布包可用 `python -m pip install ouragentteams-0.2.0-py3-none-any.whl -c requirements-release.txt`。约束文件固定直接依赖；完整的新环境仍需能取得对应平台的依赖。启动 Ollama 并拉取配置里实际使用的模型，运行 `ouragentteams config list-workers`。项目默认已有两个本地部署。使用隐藏变量或环境变量配置云凭证，不把密钥写进 YAML。示例库包含标记 local 的题目，只允许本地作者、候选及 Judge。

```bash
ouragentteams config add-worker --local --model local-model:version --revision model-digest --strengths writing
ouragentteams config add-worker --model provider/model --key-env MY_PROVIDER_KEY --revision deployment-2026-12 --price-input 1 --price-output 4
```

上面的云价格仅演示字段，实际需按部署合同填写每百万输入、输出 token 的美元价格。供应商模型别名或本地模型内容更新时同步更新 revision。角色、提示、工具协议、部署标识等变化会产生新配置摘要。可以在 config/agents.json 定义自己的助手，把项目操作标签映射到该角色：

```json
{"roles":{"release_writer":{"prompt":"依据项目材料编写中文发布说明","tools":["read_file","write_draft"]}},"operations":{"release_note":"release_writer"}}
```

## 任务与工具

`ouragentteams chat` 识别对话、澄清、委派与团队任务；保留手动 /team 和计划确认。`ouragentteams start` 直接走团队编排。工具默认关闭，只有指定工作区才可读取。写入必须指定一个新草稿文件，父目录应存在。允许相同内容的重放，已存在且内容不同的文件不会被覆盖。Git 工具只读取最近 20 条提交，精确范围可提供固化的 facts.txt。终端不会自动执行模型输出的 shell。

```bash
export OURAGENTTEAMS_PROJECT=my-project
export OURAGENTTEAMS_LOCAL_ONLY=1
ouragentteams start "先分析最近提交，再把中文更新说明写入 release-draft.md" --workspace . --draft release-draft.md
```

会话环境变量 OURAGENTTEAMS_WORKSPACE 和 OURAGENTTEAMS_DRAFT 可为 chat 指定同样的授权。OURAGENTTEAMS_WORKER 可限定首选候选；手动限定对象仍须满足资格条件。OURAGENTTEAMS_SHADOW=1 记录证据策略建议，实际使用标签基线。用单独 HOME 隔离不同用户；项目标签本身不是多租户身份验证。

## 从新题集到生效画像

1. 准备 JSONL 或 CSV。必填 case_id、operation、input、success；split 为 dev、calibration 或 holdout。可用 group 将同源题绑定于一个分区。fixtures 是每次试验复制的文件映射，draft 是允许新建的唯一路径，contains 与 file_contains 分别检查回复及产物。reference 仅给作者或裁判。CSV 的复杂字段用 JSON 字符串，可用 --mapping 指定列名映射。
2. `ouragentteams eval import examples/evals/repository.jsonl` 输出数据集 ID。样例含三个操作各六题，用于验收接口，正式发布需独立案例和人工金标。
3. `ouragentteams eval rubric DATASET writing AUTHOR` 使用指定作者模型生成不可变版本。通过 `eval show rubric ID` 查看。若需修改，将 spec 对象保存为 JSON，编辑后执行 `eval freeze DATASET writing RUBRIC.json`。示例提供一份可直接冻结的人工 Rubric。
4. 运行候选矩阵。把下面的模型、数据集、Rubric 改为实际 ID。先对 dev、calibration、holdout 各跑一次。每个 run 会在调用前打印 ID，结束给出覆盖、成本、分数、失败、区间及逐对差异。

```bash
ouragentteams eval run DATASET RUBRIC --workers qwen3.5:4b,gemma4:e2b --judge qwen3.5:4b --split dev --repeats 2 --jobs 1
ouragentteams eval report RUN
ouragentteams eval trials RUN --case-id CASE
ouragentteams eval resume RUN --jobs 1
ouragentteams eval pair RUN CASE qwen3.5:4b gemma4:e2b
```

完整题集也可用 `eval suite FILE AUTHOR --workers A,B --judge J` 批量生成各操作 Rubric。查看输出后，将操作到 Rubric ID 的 JSON 映射写为 approved.json，用同一命令加 `--approved approved.json` 执行全部操作和分区。相同配置重跑复用已完成结果。Ctrl+C 暂停，resume 补齐缺项；不确定是否已经计费的云调用保留预留额。更换 Judge 或评分合约时创建新 run；候选版本、输入、trial 序号和实验 seed 相同则复用答案。seed 控制排程及缓存身份；模型采样本身可能不可复现。

5. 人工审阅 calibration 分区的匿名回复，保留正反例。在核准记录中关联 worker、case_id、trial 和布尔 passed，再执行 `eval calibrate CAL_RUN labels.json`。标签样式为 `[{"case_id":"c1","worker":"model-a","trial":0,"passed":true}]`；真实校准需要多个标签以及正、反两类。校准命令比较模型逐项证据和人工通过判定，可通过 show 查看一致率、误通过、误拒绝。争议题可用 pair 做双向盲评；人工决定是否修改标准并重做实验。
6. `eval publish DEV_RUN my-project CALIBRATION_ID HOLDOUT_RUN` 检查数据、Judge、Rubric、候选版本匹配，完整覆盖、独立题数、裁判一致性和误通过率，并在留出集验证开发集优胜者。默认最少 10 道开发题和 10 道留出题、10 道独立校准题，最低成功率下界 0.5、最低一致率 0.8。指定 --baseline、--noninferiority、--min-saving 可再检查相对固定 Worker 的同题质量差异下界与每次成功成本。上述默认值是可调的个人版起点。样例库不满足这些默认门槛。正式比较应在查看留出结果前商定指标；放宽门槛的演示不能替代真实质量评估。
7. `eval route writing my-project --skills writing` 查看当前选人。按项目和操作发布；项目没有覆盖时允许使用显式发布到 * 的通用档案。`eval replay HOLDOUT_RUN my-project` 重跑本地 Leader 意图识别，并在留出题上比较证据路由、旧 Team 规则、各固定 Worker 及离线上界。该回放测量分类与缓存的单个操作；完整多步骤编排的实际总开销须另看端到端 trace。
8. `eval activate my-project writing PRIOR_SNAPSHOT` 切回旧版；用 off 清除此范围的覆盖。`eval trace TRACE_ID` 查看调用和选择原因；`eval feedback TRACE_ID accepted` 记录人工反馈。线上审查与用户反馈保持独立，挑选代表性失败重新加入下一版数据集。
9. 月度运行与评测预算分别使用 cost.monthly_budget_usd、cost.eval_budget_usd。API 并发调用先在 SQLite 事务中预留；失败后如账单未知，`eval ledger --pool eval` 显示挂起额度，核对供应商账单后使用 `eval reconcile ID BILLED_USD --confirm`。预估基于部署价，不含税费、工具服务费或供应商额外收费。

## 测试、发布和恢复

```bash
OURAGENTTEAMS_DISABLE_RAG=1 python -m pytest -q
python -m build --wheel
docker build -t ouragentteams:0.2 .
docker run --rm ouragentteams:0.2 eval --help
```

GitHub CI 在 PR、main 和 feature/evidence-driven-team 的推送上跑测试、密钥扫描、wheel 安装冒烟和容器冒烟。源码附带确定性集成测试，覆盖预算、失败评审、真实文件操作、两阶段依赖、跨操作路由、Judge 补判、发布回撤及恢复。真实模型验收须走部署自己的 Ollama/API；运行 eval suite 时建议先用一个小批次估算时间和费用。

`eval backup FILE` 对证据、评分、激活指针、预算取得一致的 SQLite 备份，`eval restore FILE NEW_HOME` 恢复到空位置，已有数据库不会被覆盖。完整个人环境还包括 config/、任务历史、会话和向量库，停进程后备份整个 HOME。原始评测输入、答案、草稿和人工证据保存在本机，按项目设置访问权限和备份保留期。升级先复制 HOME，导入旧配置、跑一轮影子比较，再按作用范围启用。版本回退先恢复旧 HOME 副本，避免旧代码理解新数据的差异。

## 2026-12 路由与运行语义补充

部署 revision、角色提示、工具协议与采样参数参与能力证据键；更换 revision 后必须重新评测，不能继承旧版分数。发布快照保留所有候选，包括零成功和未知成本的失败记录。路由资格使用开发集与留出集成功率下界的较小值；两组都需有可计算的每次成功成本。原始试验和评分仍由快照关联的 run/holdout 回溯。

纯文本任务排序是：已达门槛的当前部署、未评测的当前部署、已评测但未达门槛的当前部署。同档再按成本、质量、耗时和配置标签排序。没有合格证据时，chat、Team 与 `eval route` 明确给出降级提示，trace 记录 deployment、evidence_status、degraded 和原因。未评测不代表合格；如果 baseline 已经验证失败，不能仅因新版本没有证据就强制退回 baseline。如果 baseline 有合格证据而 candidate 更新了 revision，则退回 baseline。

写文件操作按实际角色是否包含 write_draft 判定。对应项目/操作已有快照（含通用 * 快照）时，只接受当前部署满足门槛的 Worker；唯一候选、手动指定、shadow、失败切换和已分配任务恢复均不能绕过。执行前再次检查，拒绝原因记录到 route_blocked/write_blocked/attempt。尚无快照时允许按角色和明确的 workspace/draft 授权执行，并提示质量尚未验证。快照停用后重新使用这一启动策略。新会话快照保存 project，恢复不随当前目录或环境变量变更项目；旧会话缺少 project 时兼容原来的环境/工作区推导。chat 与 Team 在未显式设置 PROJECT 时都优先使用 WORKSPACE 作为范围。

`config verify --infer --timeout 60` 同时检查模型发现和真实非空生成；任一配置失败返回退出码 1。报告区分 SERVICE_UNREACHABLE、MODEL_MISSING、DISCOVERY_TIMEOUT、INFERENCE_TIMEOUT、EMPTY_REPLY 和 HTTP/代理错误。127.0.0.1、localhost、IPv6 回环连接忽略环境代理，远程地址继续遵守代理配置。

回放题可增加 `acceptable_actions`（chat/clarify/delegate/team 数组）、`clarification_points`（问题必须覆盖的关键词数组）和 `acceptable_workers`。当前澄清检查是大小写不敏感的字面包含检查，不是语义 Judge。`action`、`clarification`、`worker` 各自的 accuracy 分母是对应有标注的题数（count），coverage 是该数除以整个 run 的题数；缺标注返回 accuracy=null。澄清点有标注时，未提问、空问题或遗漏任一关键词都记失败。错误动作即使缓存答案满分，也不能得到动作正确分或 policy 成功贡献。

`policy.success` 是已选 Worker 有缓存答案的题中的代理成功率；policy.coverage 表示这些题占全 run 的比例。它既不是完整 Team 执行成功率，也不是最终交付率。选择正确澄清、直接回答或团队动作时不会伪造 Worker 缓存覆盖。任何候选版本变更后旧 run 的缓存回放会被拒绝。

真实交付记录可以通过 `eval replay HOLDOUT_RUN PROJECT --outcomes outcomes.jsonl` 输入。每行例如 `{"run":"RUN_ID","case_id":"CASE_ID","action":"delegate","worker":"MODEL","trace":"TRACE_ID","success":true}`。这是由用户独立观察和提供的记录，不自动验证 trace 内容。只纳入 run/case 有效且与本次动作、Worker 一致的记录；delivery.provided 是提供数，count 是匹配数，coverage=count/总题数，success 的分母是匹配数。没有匹配交付记录时 success=null，明确表示尚未测量。

偏好使用独立 preferences 表，任务历史和 Worker 能力证据不作为偏好直接生效。`profile remember "请用中文" --project my-project` 立即生效；`--global` 明确设置全局范围。任务中由 Leader 提取的候选仅保存为 proposed，关联源 session 和项目，使用 `profile show --raw` 审阅，再 `profile confirm ID` 生效、`profile forget ID` 撤销。撤销记录不删除且不能重新确认，用户可重新明确登记。旧 user_profile.json 的摘要和 dimensions 继续读取为全局兼容配置，不自动改写为新推断。


## 稳定性迭代：控制、交付与恢复

本地生成协议已升级为 `role-json-v2-no-thinking`。分类、规划、评审使用 Ollama schema 输出；控制类调用不消耗思考 token。候选生成同样固定 think=false，部署/Judge 版本也随协议升级，旧缓存与分数保留用于审计但不能套用到新协议。升级后已有快照的写入可能被暂停，需重新评测、校准和发布。

`ouragentteams ask "任务" --workspace PATH --draft FILE --project NAME` 是统一的一次性入口：自动回答、澄清、委派或执行团队计划。完整交付退出 0，需要补充信息退出 2，失败/部分完成退出 1，取消退出 130。多轮澄清使用 chat。显式 draft 是任务交付约束，即使分类错误也必须核验实际文件、非空内容与本任务写入摘要，不能接受口头完成。已有文件自动保留并改用 `.v2`、`.v3` 新文件；提示会显示真实交付路径。文件任务直接展示磁盘文件内容，避免再生成一份与实际产物不一致的“整合稿”。

每次模型调用（包括 Leader 的规划、评审、整合和偏好提取）使用 `monitor.timeout_threshold_s` 截止时间。Ctrl+C 保存 paused 快照，超时保存 timed_out。`sessions list` 包括未完成的快照；`sessions show ID` 查看步骤、结果和产物。`resume ID` 继续中断工作，已完成但未评审的结果只补评审；`resume ID --retry-failed` 保留已通过步骤并重试失败步骤，旧运行证据不覆盖。失败写入的重试使用新草稿版本；完整/部分结果直接 resume 时明确表示是在查看旧结果。

交互内 `/status` 显示当前项目、配置、数据目录、模型、超时和授权；`/workspace PATH` 切工作区并清除旧草稿授权；`/draft FILE` 为下一次文件交付指定目标；`/leader MODEL` 验证并真正切换当前会话。独立 CLI 的 `leader switch` 必须明确 `--persist`，不再声称切换不存在的会话。`/remember 偏好` 或“记住：偏好”直接记录用户明确偏好，`/preferences`、`/confirm ID`、`/forget ID` 在同一入口审阅、确认和撤销。

评测报告新增 independent_groups，按 `group`（缺失时使用 case_id）聚合成功率、下界及配对 bootstrap。calibration 的 agreement、false_pass、false_reject 按来源组平均；默认发布门槛是每个分区至少 10 个独立来源，而非 10 个同源变体。旧校准需重新计算。cases 继续表示题数，paired_groups 显示配对来源数。失败试验保留已生成文件、已完成模型/工具步骤、已知成本与错误原因；unknown cost 仍不会冒充零成本。

命名评测流程：

```bash
ouragentteams eval wizard release-check --file examples/evals/repository.jsonl --author qwen3.5:4b --workers qwen3.5:4b,gemma4:e2b --judge qwen3.5:4b
# 打开输出目录中的 rubric-N.json，审阅/修改后明确批准运行：
ouragentteams eval wizard release-check --run
# 查看 labels-N-review.jsonl，填写 labels-N.json 的 passed 为人工 true/false：
ouragentteams eval wizard release-check --publish my-project --operation writing
```

向导保留实验名称、细则文件、运行 ID 和人工标签，再次 --run 复用已有试验、补齐缺项。候选版本变化会生成新实验运行，并保留上一版本人工标签副本。发布逐操作执行，仍走默认门槛；小样例不足时应得到明确拒绝，不自动降低质量标准。

真实本机验收脚本：`python scripts/acceptance_local.py --output /tmp/ouragentteams-acceptance-new`。使用独立 HOME 和工作区、强制 LOCAL_ONLY，不发布能力记录；执行问候、多轮澄清、文件交付、Leader 自动规划的依赖任务、生成后主动中断/恢复及草稿修改，保存 report.json、SQLite 证据和实际文件。该脚本验证执行链路，不替代正式的校准和留出集能力评估。

项目（含通用 * 范围）已有任意发布记录后，新操作或角色别名同样需要自己的合格写入证据。`editor` 不继承 `changelog` 的评分，也不能利用尚无同名快照重新开启首次运行权限。只有没有生效发布记录的范围才允许显式授权的首次写入。

读取型角色在有工作区授权时必须留下实际 read_file/git_log 记录，口头说无法读取不能算完成。工具参数使用与权限一致的 JSON schema；非 Git 工作区不暴露 git_log。分类和计划的 operation 仅可从配置注册的操作名选择，禁止将工具名拼成新的操作来执行。
