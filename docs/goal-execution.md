# 持续目标执行（第一阶段）

`start`、`ask` 的委派任务及 `chat` 的委派/团队任务共用目标执行器。简单闲聊仍直接回答。目标在限定预算内经历执行、验收、修订；只有验收通过才标为 `delivered`。旧版会话仍可使用原有 `resume --retry-failed`。

## 第一个文件任务

在仓库根目录运行，Python 3.11+，先启动 Ollama 并用 `ouragentteams config verify --infer` 核对配置中的模型。

```sh
export OURAGENTTEAMS_LOCAL_ONLY=1
export OURAGENTTEAMS_DISABLE_RAG=1
mkdir -p /tmp/oat-demo
printf '%s\n' 'abc123 修复预算重复预留。def456 新增项目偏好隔离。' > /tmp/oat-demo/facts.txt
ouragentteams start '读取 facts.txt，生成两条简洁中文发布说明，保留对应提交号，保存为 release.md。' \
  --workspace /tmp/oat-demo --draft release.md \
  --acceptance examples/goals/release.json \
  --max-rounds 3 --max-calls 80 --max-seconds 900
```

运行会显示会话 ID、验收差距和修订路径。框架不覆盖原文件；修订文件使用 `.v2`、`.v3` 等新名称，并显示实际交付位置。模型验收会收到本轮授权路径、实际文件凭据及已读取的源材料。首次使用尚无能力快照时，会显示质量尚未校准；已有发布快照的项目仍执行原有写入质量门槛。

## 验收条件

`--acceptance` 接收 JSON 对象：

- `checks`：`contains` / `not_contains` 的 `value` 是非空字符串；`max_lines` / `max_chars` 的 `value` 是正整数。检查实际交付文件的文本；纯文本任务检查最终回复。`max_lines` 去掉首尾空白后计行，`max_chars` 按 Unicode 字符数计数。
- `criteria`：可选的语义验收条目列表。提供时，模型必须逐条返回判定和依据，框架据此汇总；不能临时增加新的验收项。适合明确限定写作、事实或格式要求。它仍属于模型判断，不等同于客观检查。
- `required_inputs`：缺失信息名称到澄清问题的映射，例如 `{"recipient":"邮件发给谁？"}`。这些显式前置条件未补齐时，不执行任务。

无显式检查时，仍检查非空结果、子任务完成状态、文件与写入凭据，并由 Leader 对照原始要求进行模型验收。报告将客观检查与 `model_assessment` 分开，模型判断不等同于独立事实证明。模型评分不能覆盖客观失败，也不发布长期能力证据。事实来源较多时，验收上下文只包含有限的源材料摘录，完整工具记录保存在本地事件日志。

## 暂停、补充与恢复

```sh
ouragentteams sessions list
ouragentteams sessions show SESSION_ID
ouragentteams resume SESSION_ID
ouragentteams resume SESSION_ID --answer '收件人是项目团队，目的是通知周五下午三点开会'
ouragentteams resume SESSION_ID --input recipient=项目团队
```

Ctrl+C 保存 `paused`。`waiting_input` 显示缺失信息；`chat` 中下一条补充信息会继续同一个目标，进程重启后也能通过会话 ID 补充。`--answer` 用于自然语言澄清，`--input key=value` 用于契约声明的必填字段。

正常完成后再次 `resume` 只返回保存的结果。`blocked` 与 `budget_exhausted` 不会由 watchdog 自动重试，恢复不会重置预算。检查原因后创建新任务；第一阶段尚不支持修改已有目标的预算或权限。旧版非目标会话的 `--retry-failed` 仍保持原行为。

## 预算与持久化边界

- 默认最多 3 轮、80 次模型调用、900 秒。模型调用包括规划、生成、评审、验收和工具循环中的请求。失败或被中断的已发起调用也占额度。USD 限额继续由 `--budget` 及云端预留账本控制。
- 每轮失败保存验收、结果摘要、源材料和工具事件；修订复用成功的前置任务。连续两轮交付文本不变会停止。模型生成的修复计划必须通过依赖校验。
- 正常暂停及等待用户时冻结剩余时间。意外进程终止保留绝对截止时间，停机时间仍计入预算，防止反复崩溃绕过限额。
- 文件工具执行前保存目标路径和内容摘要，文件发布后保存凭据。恢复时若文件与执行前摘要一致，补记结果并重新评审，不重新生成文件；若内容已被修改则阻断。文件和快照分别原子写入，恢复以核对副作用为基础，不声称跨文件/数据库事务的 exactly-once。
- 会话锁防止同一目标并发执行；恢复在锁内重读快照。任务记录、用户偏好和发布能力证据保持分离。

Python API 可以显式启用目标执行：

```python
orch = Orchestrator(cfg).enable_goal(
    {"checks": [{"kind": "contains", "value": "验收文本"}]},
    max_rounds=3, max_calls=80, max_seconds=900,
)
result = await orch.run("具体任务")
```

不调用 `enable_goal()` 的旧 Python API 保持有限计划执行语义。工具执行协议已升级，原部署能力记录不会自动用于新协议，应重新评测后发布。

## 验证方法与范围

```sh
OURAGENTTEAMS_DISABLE_RAG=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q
python scripts/acceptance_goal.py --output /tmp/oat-goal-acceptance
```

真实模型验收脚本使用临时合成资料和独立数据目录，强制 LOCAL_ONLY。它明确注入一个草稿缺陷来验证修订，并在另一个子进程实际写入文件之后、保存回执之前使用 `os._exit` 退出，再由新进程恢复。还测试缺失信息补充与矛盾条件下的有界停止。脚本不会发布能力快照。

此阶段覆盖已有的读取/Git/草稿工具；尚未实现后台任务队列、通用插件 API、外部消息发送的幂等恢复、跨机器调度或长期无人值守压力验证。
