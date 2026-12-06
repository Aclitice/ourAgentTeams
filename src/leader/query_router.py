"""Query Router: Leader classifies each user query and routes to the best available model.

Flow (Single mode):
  1. Leader LLM does a lightweight classification (category, needs_tools, preferred_skill, complexity)
  2. Router matches classification against available workers' strengths + historical profiles
  3. Returns the chosen WorkerEntry (or None → Leader answers itself) plus any user-facing hints
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from src.config import AppConfig, WorkerEntry
from src.memory.capability_store import get_profile
from src.models.base import BaseModelWorker

# ── Classification prompt (kept short for fast inference) ────────────────────

CLASSIFY_PROMPT = """你是一个路由分类器，只决定当前用户消息该如何处理，历史对话仅作上下文。
action 必须为 chat、clarify、delegate、team 之一：
- chat：问候、询问助手能力、简单知识问答，直接回答，不反问用户想做什么。
- clarify：完成当前任务必需的信息确实缺失。question 写具体问题。历史中已回答的信息不得重复询问。
先填写 missing_information：列出真正缺少的用户信息。定制邮件没有收件人、目的或内容时必须列出缺项并 clarify；不得委派给 Worker 再让它问同样的问题。信息已在历史或当前消息给出则不列为缺失；指定了可读取材料时，读取材料不是需要用户补充的信息。问候和简单问题不需要额外信息。
- delegate：信息足够、单个 Worker 能完成的具体任务，包括用户补充完澄清问题后继续原任务。
- team：需要多个有依赖关系的执行步骤。
operation 使用具体操作标签，chat 用 general，普通写作用 writing，读取仓库事实用 git_summary，写文件用 changelog。
category 为 reasoning、knowledge、coding、creative、general；preferred_skill 为能力标签。
needs_tools 为布尔值；complexity 为 simple 或 complex；无需澄清时 question 为空字符串。
不要回答任务本身，只输出分类 JSON。"""


# ── Skill → category mapping (for matching workers) ─────────────────────────

_CATEGORY_SKILLS: dict[str, set[str]] = {
    "reasoning": {"reasoning", "math", "logic", "analysis", "thinking"},
    "knowledge": {"knowledge", "research", "rag", "search"},
    "coding": {"coding", "backend", "frontend", "database", "devops", "code_review"},
    "creative": {"creative", "writing", "design", "copywriting"},
    "general": {"general"},
}


@dataclass
class ClassifyResult:
    category: str = "general"
    needs_tools: bool = False
    preferred_skill: str = "general"
    complexity: str = "simple"
    raw: str = ""
    action: str = "delegate"
    question: str = ""
    operation: str = "general"
    valid: bool = True


@dataclass
class RouteResult:
    worker: WorkerEntry | None = None
    hint: str = ""
    classify: ClassifyResult = field(default_factory=ClassifyResult)
    is_fallback: bool = False
    blocked: bool = False


def _extract_json(text: str) -> dict:
    text = text.strip()
    if "```json" in text:
        text = text.split("```json", 1)[1]
    if "```" in text:
        text = text.split("```", 1)[0]
    return json.loads(text.strip())


async def classify(leader: BaseModelWorker, user_input: str, *, tool_context: str = "") -> ClassifyResult:
    """Ask Leader to classify a user query (single fast LLM call)."""
    from src.leader.roles import catalog, operation_names
    roles, operations = catalog()
    prompt = CLASSIFY_PROMPT.format(user_input=user_input)
    prompt += "\n可用操作：" + json.dumps(operations, ensure_ascii=False)
    prompt += "\n闲聊用 chat；必要信息缺失用 clarify 并询问；需要有依赖的多个步骤用 team。"
    prompt += "\n写入文件必须使用具备 write_draft 的角色对应操作；不能把写文件归为普通 writing。"
    prompt += "\n角色工具：" + json.dumps({k: v["tools"] for k, v in roles.items()})
    if tool_context:
        prompt += "\n当前执行环境授权（工具由后续角色执行，分类器不直接读文件）：\n" + tool_context
    from src.models.bounded import json_chat
    from src.models.contracts import INTENT
    examples = [
        {"role": "user", "content": "帮我写一封请假邮件。"},
        {"role": "assistant", "content": json.dumps({"missing_information": ["收件人", "请假时间和原因"], "action": "clarify", "question": "写给谁、请假时间和原因是什么？", "operation": "writing", "category": "creative", "preferred_skill": "writing", "needs_tools": False, "complexity": "simple"}, ensure_ascii=False)},
        {"role": "user", "content": "写给主管，下周一上午因体检请假，请写两句话。"},
        {"role": "assistant", "content": json.dumps({"missing_information": [], "action": "delegate", "question": "", "operation": "writing", "category": "creative", "preferred_skill": "writing", "needs_tools": False, "complexity": "simple"}, ensure_ascii=False)},
    ]
    from copy import deepcopy
    schema = deepcopy(INTENT)
    schema["properties"]["operation"] = {"type": "string", "enum": operation_names()}
    resp = await json_chat(leader, schema=schema,
        messages=[{"role": "system", "content": prompt}, *examples, {"role": "user", "content": "以下是本次独立会话，请只使用其中的信息：\n" + user_input}],
        temperature=0,
        max_tokens=768,
    )
    try:
        data = _extract_json(resp.content)
        if not isinstance(data,dict) or any(not isinstance(data[k],str) for k in
                ("operation","category","question","action","complexity","preferred_skill") if k in data):
            raise ValueError("Invalid intent structure")
        if type(data.get("needs_tools",False)) is not bool or data.get("action","delegate") not in (
                "chat","delegate","clarify","team"):
            raise ValueError("Invalid intent fields")
    except (ValueError, IndexError):
        return ClassifyResult(raw=resp.content, valid=False)

    missing = data.get("missing_information", [])
    if not isinstance(missing, list) or any(not isinstance(item, str) for item in missing):
        return ClassifyResult(raw=resp.content, valid=False)
    if missing:
        data["action"] = "clarify"
        data["question"] = data.get("question") or "请补充：" + "、".join(missing)
    return ClassifyResult(
        category=data.get("category", "general"),
        needs_tools=bool(data.get("needs_tools", False)),
        preferred_skill=data.get("preferred_skill", "general"),
        complexity=data.get("complexity", "simple"),
        raw=resp.content,
        valid="action" in data and data.get("operation") in operation_names(),
        action=data.get("action","delegate"),question=data.get("question",""),
        operation=data.get("operation") or data.get("preferred_skill","general"),
    )


def _worker_skill_score(worker: WorkerEntry, cr: ClassifyResult) -> float:
    """Score a worker's fit for a classified query."""
    target_skills = _CATEGORY_SKILLS.get(cr.category, set()) | {cr.preferred_skill}
    w_strengths = {s.lower() for s in worker.strengths}
    overlap = len(target_skills & w_strengths)

    profile = get_profile(worker.model)
    avg_q = profile.get("performance", {}).get("quality", {}).get("avg_score", 5.0)

    return overlap * 3.0 + avg_q


_CATEGORY_MODEL_HINTS: dict[str, str] = {
    "reasoning": "deepseek-r1 / qwen3 等 thinking 模型",
    "knowledge": "支持 RAG 检索或长上下文的模型",
    "coding": "专长编码的模型（如 deepseek-coder, qwen-coder 等）",
    "creative": "创意写作模型",
}


def dispatch_action(cr):
    """Resolve the effective action used by interactive dispatch and replay."""
    import os
    from src.leader.policy import writes_files
    if not cr.valid:
        return "clarify"
    if cr.action == "chat" and (writes_files(cr.operation) or os.environ.get("OURAGENTTEAMS_WORKER")):
        return "delegate"
    return cr.action


def route(cr: ClassifyResult, cfg: AppConfig, trace="", *, project=None, exclude=()) -> RouteResult:
    """Pick the best available worker for a classified query.

    Returns RouteResult with worker=None when Leader should answer itself.
    """
    if not cr.valid:
        return RouteResult(None, "无法可靠识别任务，请补充目标和交付要求。", cr, True, True)
    all_workers = cfg.workers_local + cfg.workers_api
    if not all_workers:
        from src.leader.policy import writes_files
        if writes_files(cr.operation):
            return RouteResult(None,"写入已暂停：没有可用 Worker",cr,True,True)
        return RouteResult(
            worker=None,
            hint="当前没有可用的工作模型，Leader 将直接回答。",
            classify=cr,
            is_fallback=True,
        )

    from src.leader.policy import choose, writes_files
    try:
        worker = choose(cfg, cr.operation, _CATEGORY_SKILLS.get(cr.category,set()) | {cr.preferred_skill}, trace=trace, project=project, exclude=exclude)
    except ValueError as exc:
        return RouteResult(None,str(exc),cr,True,writes_files(cr.operation))
    from src.leader.policy import routing_notice
    from src.memory.evidence import Evidence
    from src.models.gateway import project_scope
    return RouteResult(worker=worker, classify=cr,
                       hint=routing_notice(Evidence(), project or project_scope(), cr.operation, worker))
