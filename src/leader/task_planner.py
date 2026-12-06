"""Task Planner: Leader analyses a user task and produces structured subtasks.

The Leader LLM receives the task description (possibly sanitized),
context from RAG, and available worker capabilities, then outputs a
structured JSON plan of subtasks with importance scores.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any

from src.models.base import BaseModelWorker

PLAN_PROMPT_TEMPLATE = """\
你是一个多智能体团队的 Leader，负责把用户任务拆解为可独立执行的子任务。

## 可用工具（MCP）
{tool_context}

## 可用工作模型及其擅长领域
{worker_capabilities}

## 用户偏好
{user_preferences}

## 过去类似任务的参考（RAG 检索结果）
{rag_context}

## 当前任务
{task_description}

## 你的职责
1. 分析任务目标、约束和所需能力
2. 将任务拆解为若干可并行或串行的子任务
3. 为每个子任务评估重要性（1-10，10最重要）
4. 文件材料（如 facts.txt）使用 research + read_file；只有明确请求真实 Git 历史时才使用 git_summary。子任务描述必须保留用户指定的材料路径，不得把读取文件改成读取 Git 历史。
5. 标注子任务之间的依赖关系。operation 使用可评测操作名，仓库分析用 git_summary，生成变更日志用 changelog，文字创作用 writing。

## 输出格式（严格 JSON）
```json
{{
  "analysis": "对任务的整体分析（1-2句话）",
  "subtasks": [
    {{
      "id": "sub_1",
      "title": "子任务标题",
      "description": "详细描述，包含具体要求",
      "importance": 8,
      "operation": "git_summary",
      "required_skills": ["backend", "database"],
      "depends_on": [],
      "estimated_tokens": 2000
    }}
  ]
}}
```
只输出 JSON，不要附加任何其他文字。
"""


@dataclass
class Subtask:
    id: str
    title: str
    description: str
    importance: int = 5
    required_skills: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    estimated_tokens: int = 2000
    assigned_model: str | None = None
    status: str = "pending"
    result: str | None = None
    operation: str = "general"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "importance": self.importance,
            "required_skills": self.required_skills,
            "depends_on": self.depends_on,
            "estimated_tokens": self.estimated_tokens,
            "assigned_model": self.assigned_model,
            "status": self.status,
            "result": self.result,
            "operation": self.operation,
        }


@dataclass
class TaskPlan:
    analysis: str
    subtasks: list[Subtask]
    raw_response: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "analysis": self.analysis,
            "subtasks": [s.to_dict() for s in self.subtasks],
        }


def _build_capabilities_text(profiles: dict) -> str:
    lines: list[str] = []
    for model, p in profiles.items():
        strengths = p.get("strengths", [])
        verdict = p.get("verdict", {}).get("status", "unknown")
        avg_q = p.get("performance", {}).get("quality", {}).get("avg_score", "N/A")
        lines.append(f"- {model}: 擅长 {', '.join(strengths) or '未知'} | 质量均分 {avg_q} | 状态 {verdict}")
    return "\n".join(lines) or "无已知工作模型信息"


def _extract_json(text: str) -> dict:
    """Try to extract a JSON object from LLM output that may contain markdown fences."""
    text = text.strip()
    if "```json" in text:
        text = text.split("```json", 1)[1]
    if "```" in text:
        text = text.split("```", 1)[0]
    text = text.strip()
    return json.loads(text)


async def plan_task(
    leader: BaseModelWorker,
    task_description: str,
    *,
    worker_profiles: dict | None = None,
    user_preferences: str = "",
    rag_context: str = "",
    tool_context: str = "",
    required_draft: str | None = None,
    max_subtasks: int | None = None,
) -> TaskPlan:
    """Ask the Leader LLM to decompose a task into subtasks."""
    prompt = PLAN_PROMPT_TEMPLATE.format(
        worker_capabilities=_build_capabilities_text(worker_profiles or {}),
        user_preferences=user_preferences or "无已知偏好",
        rag_context=rag_context or "无参考信息",
        tool_context=tool_context or "当前未提供可调用工具",
        task_description=task_description,
    )

    from src.models.bounded import json_chat
    from src.models.contracts import PLAN
    from copy import deepcopy
    from src.leader.roles import operation_names
    from src.leader.policy import writes_files
    available_operations = [op for op in operation_names() if required_draft or not writes_files(op)]
    schema = deepcopy(PLAN)
    if max_subtasks is not None:
        schema["properties"]["subtasks"]["maxItems"] = max_subtasks
        prompt += f"\n本轮最多 {max_subtasks} 个子任务，只规划当前必要的增量工作。"
    schema["properties"]["subtasks"]["items"]["properties"]["operation"] = {"type": "string", "enum": available_operations}
    prompt += "\noperation 必须逐字选自：" + json.dumps(available_operations, ensure_ascii=False)
    prompt += "。operation 不是工具名，禁止 researcher.read_file、editor.write_draft 等组合名称。"
    from src.leader.policy import writes_files
    writers = [op for op in operation_names() if writes_files(op)]
    if required_draft:
        prompt += (f"\n本任务必须实际生成文件 {required_draft}。恰好一个子任务的 operation 必须选自 {writers}，只写一次，其他步骤不能重复写入。"
                   "writing/creative 只生成文字，无法写文件，不能用它们作为文件交付步骤。")
    messages = [{"role": "user", "content": prompt}]
    from jsonschema import validate, ValidationError
    from src.leader.dependency_validator import validate_dependencies, DependencyCycleError, DependencyValidationError
    for revision in range(2):
        resp = await json_chat(leader, schema=schema, messages=messages,
                               temperature=0.3, max_tokens=4096)
        try:
            try:
                data = _extract_json(resp.content)
            except (json.JSONDecodeError, IndexError) as exc:
                raise ValueError("Leader 未生成有效计划，请重试或补充任务信息") from exc
            if not isinstance(data, dict) or not isinstance(data.get("subtasks"), list) or not data["subtasks"]:
                raise ValueError("Leader 计划缺少有效子任务")
            try:
                validate(data, schema)
            except ValidationError as exc:
                raise ValueError("Leader 计划字段无效：" + exc.message) from exc
            if required_draft and sum(writes_files(st["operation"]) for st in data["subtasks"]) != 1:
                raise ValueError("Leader 计划必须包含恰好一个实际文件写入步骤，未执行任何子任务")
            ids = [st["id"] for st in data["subtasks"]]
            if any(not value.strip() for value in ids) or len(set(ids)) != len(ids):
                raise ValueError("Leader 计划包含空的或重复的子任务 ID")
            # Incremental repair plans may depend on retained tasks: GoalRunner
            # validates their combined graph after mapping the new IDs.
            if max_subtasks is None:
                validate_dependencies(data["subtasks"])
            break
        except (ValueError, DependencyCycleError, DependencyValidationError) as exc:
            if revision:
                raise ValueError(str(exc)) from exc
            messages.extend([
                {"role": "assistant", "content": resp.content},
                {"role": "user", "content": "计划校验失败：" + str(exc) +
                 "。修正错误并返回完整计划，保留原始目标与工具限制。depends_on 只能引用实际子任务 ID，无依赖用空数组 []，不能填 none/null。"},
            ])

    subtasks = []
    for s in data.get("subtasks", []):
        subtasks.append(Subtask(
            id=s.get("id", f"sub_{uuid.uuid4().hex[:8]}"),
            title=s.get("title", "未命名子任务"),
            description=s.get("description", ""),
            importance=int(s.get("importance", 5)),
            operation=s.get("operation") or next(iter(s.get("required_skills") or []), "general"),
            required_skills=s.get("required_skills", []),
            depends_on=s.get("depends_on", []),
            estimated_tokens=int(s.get("estimated_tokens", 2000)),
        ))

    if not subtasks:
        subtasks = [Subtask(
            id=f"sub_{uuid.uuid4().hex[:8]}",
            title="完整任务",
            description=task_description,
            importance=7,
        )]

    return TaskPlan(
        analysis=data.get("analysis", ""),
        subtasks=subtasks,
        raw_response=resp.content,
    )
