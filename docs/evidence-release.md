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

GitHub CI 在 PR/main 上跑测试、密钥扫描、wheel 安装冒烟和容器冒烟。源码附带确定性集成测试，覆盖预算、失败评审、真实文件操作、两阶段依赖、跨操作路由、Judge 补判、发布回撤及恢复。真实模型验收须走部署自己的 Ollama/API；运行 eval suite 时建议先用一个小批次估算时间和费用。

`eval backup FILE` 对证据、评分、激活指针、预算取得一致的 SQLite 备份，`eval restore FILE NEW_HOME` 恢复到空位置，已有数据库不会被覆盖。完整个人环境还包括 config/、任务历史、会话和向量库，停进程后备份整个 HOME。原始评测输入、答案、草稿和人工证据保存在本机，按项目设置访问权限和备份保留期。升级先复制 HOME，导入旧配置、跑一轮影子比较，再按作用范围启用。版本回退先恢复旧 HOME 副本，避免旧代码理解新数据的差异。
