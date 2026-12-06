# 第二阶段验收：安装、诊断、模型接入

日期：2026-12-06。基于功能分支 `debd67f` 开发，未修改 main。
[原始命令、日志、快照、文件摘要和失败记录](validation/install-2026-12-06.json)。

## 新安装

在 `/tmp/oat-phase2-clean/venv` 新建 Python 3.11 虚拟环境。首次使用正常的
`pip install /tmp/oat-phase2-clean/dist/*.whl` 解析和安装依赖，未使用 `--no-deps` 跳过依赖安装。
随后开发修复重新构建 wheel 并更新已安装包；完整验收在仓库外另建 home 和工作区。
确认模块从 venv 的 `site-packages/src` 加载；未安装 LiteLLM、Chroma、Presidio。
`pip check` 无冲突。初始化、文件任务、恢复均通过安装后的 CLI 完成，没有 PYTHONPATH 注入。

全新核心环境 **158 passed**。原有完整依赖环境也为 **158 passed**。
新增覆盖：初始化/重复初始化备份、隐私预算保留、API 凭据不落盘、端点/思考参数版本隔离、
模型缺失/连接错误/超时/截断诊断、远端 Leader 脱敏与预算、免费自托管和未知成本区分、
真实授权上下文、无效依赖修订上限及失败阻断、当前 Leader 不可误删。

## 真实模型完整任务

机器为 macOS arm64，Ollama 服务版本和模型 digest 见原始记录。全部成功任务设置
`OURAGENTTEAMS_LOCAL_ONLY=1`，使用 qwen3.5:4b，任务与输入文件相同。

| 协议 | 完整任务耗时 | 目标调用数 | 验收 | 交付后恢复 |
| --- | ---: | ---: | --- | --- |
| Ollama 原生 HTTP | 52.35 秒 | 11 | delivered，第一轮通过 | 无额外调用，文件摘要不变 |
| OpenAI 兼容 HTTP，reasoning_effort=none | 63.29 秒 | 13 | delivered，第一轮通过 | 无额外调用，文件摘要不变 |

每次从 init 开始，运行 doctor --infer、start、resume；没有预制计划或模拟模型回复。
任务自动读取 facts.txt，写出含 abc123 / def456 的两条发布说明；客观检查文件存在、
摘要、提交号和行数，模型按固定 criteria 验收。以上单次耗时仅是运行记录，不是性能保证。
初次双模型团队初始化还对 qwen3.5:4b 与 gemma4:e2b 都完成了真实生成和 JSON 探测。

复现（先在新的 venv 正常安装当前 wheel）：

```bash
python scripts/acceptance_install.py --python /tmp/fresh/bin/python --output /tmp/new-acceptance
```

输出目录必须不存在；脚本会拒绝覆盖旧验收。`--provider` 可单独验证一种协议；
`--model` 可选择其他候选，不会降低验收标准以适应模型。

## 真实失败推动的修复与限制

1. Gemma 曾要求用户粘贴已授权 facts.txt。预检此前缺少实际工具授权和文件名上下文；已修复，并有针对性测试。
2. Gemma 随后生成 `depends_on: ["none"]` 或 `[""]`。新增一次有上限的校验反馈，第二次仍错就阻断，未执行写入。该模型在本次兼容接口的完整规划验收仍不合格；不能因 doctor 成功就认定适合作 Leader。
3. Qwen 在兼容接口默认思考设置下返回过空正文。增加显式 reasoning_effort 配置、部署版本隔离和输出截断诊断；设置 none 后完整任务通过。
4. 本机 Docker daemon 不可连接，未宣称本机容器构建通过。CI 已增加真正独立 venv 的 wheel 安装检查，保留镜像构建和 CLI 冒烟任务，远端结果另行核对。

未实测付费云服务、Windows、llama.cpp、vLLM、LM Studio；协议适配成功不代表这些后端已逐个验收。
真实任务脚本关闭 watchdog，避免测试遗留监护进程；既有中断恢复、监护状态与写入恢复使用离线回归保护。
本阶段是可分发的开发版本，不是“任意模型均能可靠完成任务”的稳定版承诺。
