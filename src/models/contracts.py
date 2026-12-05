"""Local structured-generation contracts; Python validation remains authoritative."""
def object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}

STRING = {"type": "string"}
INTENT = object_schema({
    "missing_information": {"type": "array", "items": STRING},
    "action": {"type": "string", "enum": ["chat", "clarify", "delegate", "team"]},
    "question": STRING, "operation": STRING, "category": STRING, "preferred_skill": STRING,
    "needs_tools": {"type": "boolean"}, "complexity": STRING,
})
PLAN = object_schema({
    "analysis": STRING,
    "subtasks": {"type": "array", "minItems": 1, "maxItems": 12, "items": object_schema({
        "id": STRING, "title": STRING, "description": STRING, "operation": STRING,
        "importance": {"type": "integer", "minimum": 1, "maximum": 10},
        "estimated_tokens": {"type": "integer", "minimum": 1},
        "required_skills": {"type": "array", "items": STRING},
        "depends_on": {"type": "array", "items": STRING},
    })},
})
REVIEW = object_schema({
    "quality_score": {"type": "number", "minimum": 1, "maximum": 10},
    "passed": {"type": "boolean"}, "issues": {"type": "array", "items": STRING},
    "suggestions": STRING, "summary": STRING,
})


RUBRIC = object_schema({
    "dimensions": {"type": "array", "minItems": 1, "maxItems": 6, "items": object_schema({
        "id": {"type": "string", "minLength": 1},
        "weight": {"type": "number", "exclusiveMinimum": 0, "maximum": 1},
        "fail": {"type": "string", "minLength": 1},
        "pass": {"type": "string", "minLength": 1},
        "required": {"type": "boolean"},
    })},
    "threshold": {"type": "number", "exclusiveMinimum": 0, "maximum": 1},
})


def judgment_schema(rubric):
    return object_schema({"grades": object_schema({d["id"]: object_schema({
        "score": {"type": "number", "minimum": 0, "maximum": 1},
        "evidence": {"type": "string", "minLength": 1},
    }) for d in rubric["dimensions"]})})


def tool_call_schema(tools):
    arguments = {
        "read_file": {"path": STRING},
        "git_log": {},
        "write_draft": {"path": STRING, "content": STRING},
    }
    return {"anyOf": [object_schema({"tool": {"const": name},
                                    "args": object_schema(arguments[name])}) for name in sorted(tools)]}
