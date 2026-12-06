"""Bounded, explicit requests accepted by the local workbench."""
import jsonschema

S = lambda limit=2000: {"type": "string", "maxLength": limit}
B = {"type": "boolean"}
N = {"type": "number", "minimum": 0, "maximum": 100000}
MODEL = {
    "model": S(200), "provider": {"enum": ["auto", "ollama", "openai-compatible", "litellm"]},
    "base_url": S(2000), "remote": B, "key_env": S(100), "credential": S(4000),
    "price_input": N, "price_output": N, "revision": S(200),
    "structured_output": B, "reasoning_effort": S(32),
}
SCHEMAS = {
    "setup": {**MODEL, "force": B, "recheck": B, "answer": S(10000), "timeout": {"type":"integer","minimum":1,"maximum":1800}},
    "discover": {k:v for k,v in MODEL.items() if k in {"provider","base_url","remote","key_env","credential"}},
    "model_save": {**MODEL, "roles": {"type":"array","items":S(100),"maxItems":50},
                   "strengths": {"type":"array","items":S(100),"maxItems":50}},
    "model_remove": {"model": S(200)},
    "team_save": {"leader":S(200), "budget":N, "privacy": {"enum":["balanced","strict"]},
                  "timeout":{"type":"integer","minimum":1,"maximum":1800}},
    "diagnose": {"infer":B},
    "task": {"task":S(30000), "workspace":S(4000), "draft":S(1000), "project":S(1000),
             "acceptance":{"type":"object"}, "budget":N,
             "max_rounds":{"type":"integer","minimum":1,"maximum":20},
             "max_calls":{"type":"integer","minimum":1,"maximum":1000},
             "max_seconds":{"type":"integer","minimum":1,"maximum":86400}},
    "resume": {"session":S(100), "answer":S(10000), "inputs":{"type":"object","additionalProperties":S(10000)}},
    "sample": {}, "pause": {"job":S(100)},
}
SCHEMAS["workflow_save"] = {"definition": {"type": "object"}, "template": S(100), "base_version": {"type": "integer", "minimum": 1}}
SCHEMAS["workflow_run"] = {k: v for k, v in SCHEMAS["task"].items() if k not in {"task", "acceptance", "max_rounds"}}
SCHEMAS["workflow_run"].update(template=S(100), version={"type": "integer", "minimum": 1})
REQUIRED = {"workflow_save": ["definition"], "workflow_run": ["template", "version"], "model_save":["model","provider"], "model_remove":["model"], "team_save":["leader","budget","privacy","timeout"],
            "task":["task"], "resume":["session"], "pause":["job"]}


def validate(action, data):
    if action not in SCHEMAS:
        raise ValueError("未知操作")
    try:
        jsonschema.validate(data, {"type":"object", "properties":SCHEMAS[action],
            "required":REQUIRED.get(action, []), "additionalProperties":False})
    except jsonschema.ValidationError:
        raise ValueError("请求字段或取值不正确") from None
    if action == "workflow_save":
        from src.leader.workflows import validate_definition
        validate_definition(data["definition"])
    if action == "task":
        from src.leader.goal import contract
        contract(data.get("acceptance"))
        if not data['task'].strip():
            raise ValueError("请填写任务目标")
        if data.get('draft') and not data.get('workspace'):
            raise ValueError("文件交付需要指定工作区")
    return data
