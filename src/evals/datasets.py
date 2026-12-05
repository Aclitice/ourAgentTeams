"""Import immutable tasks and freeze validated scoring contracts."""
import csv
import json
import math
from pathlib import Path

from src.leader.roles import confined
from src.memory.evidence import fingerprint

ACTIONS = {"chat", "clarify", "delegate", "team"}
SPLITS = {"dev", "calibration", "holdout"}


def load_cases(path, mapping=None):
    path = Path(path)
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = (
            list(csv.DictReader(f))
            if path.suffix.lower() == ".csv"
            else [json.loads(line) for line in f if line.strip()]
        )
    if not rows:
        raise ValueError("Empty dataset")
    ids, prompts, groups = set(), set(), {}
    cases = []
    for index, raw in enumerate(rows, 1):
        row = {(mapping or {}).get(k, k): v for k, v in raw.items()}
        for field in ("case_id", "operation", "input", "success"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ValueError(f"Row {index}: missing {field}")
        for field, default in [
            ("fixtures", {}),
            ("contains", []),
            ("file_contains", []),
        ]:
            value = row.get(field) or default
            row[field] = json.loads(value) if isinstance(value, str) else value
        for field in ("acceptable_actions", "clarification_points", "acceptable_workers"):
            if field not in row or row[field] == "":
                row.pop(field, None)
                continue
            values = json.loads(row[field]) if isinstance(row[field], str) else row[field]
            if (not isinstance(values, list) or not values or
                    any(not isinstance(v, str) or not v.strip() for v in values)):
                raise ValueError(f"Row {index}: {field} must be a nonempty list of strings")
            row[field] = [v.strip() for v in values]
        actions = set(row.get("acceptable_actions", []))
        if actions - ACTIONS or (row.get("clarification_points") and "clarify" not in actions):
            raise ValueError(f"Row {index}: invalid action or clarification label")
        if row.get("acceptable_workers") and actions and "delegate" not in actions:
            raise ValueError(f"Row {index}: worker labels require delegation")
        if len(row["input"]) > 250000 or len(row["fixtures"]) > 50:
            raise ValueError("Case exceeds supported size")
        if not isinstance(row["fixtures"], dict) or any(
            not isinstance(v, str) for v in row["fixtures"].values()
        ):
            raise ValueError("fixtures must be a text file mapping")
        for name in [*row["fixtures"], *([row["draft"]] if row.get("draft") else [])]:
            confined(Path("/fixture"), name)
        if row.get("draft") in row["fixtures"]:
            raise ValueError("Draft must be a new file")
        for field in ("contains", "file_contains"):
            if not isinstance(row[field], list) or any(
                not isinstance(x, str) or not x for x in row[field]
            ):
                raise ValueError(f"{field} must be an array of strings")
        if row["file_contains"] and not row.get("draft"):
            raise ValueError("file_contains requires a draft")
        if row.get("schema"):
            from jsonschema import Draft202012Validator

            if isinstance(row["schema"], str):
                row["schema"] = json.loads(row["schema"])
            if not isinstance(row["schema"], dict):
                raise ValueError("schema must be a JSON object")
            stack = [row["schema"]]
            while stack:
                item = stack.pop()
                if isinstance(item, dict):
                    if any(
                        k in item and not str(item[k]).startswith("#")
                        for k in ("$ref", "$dynamicRef")
                    ):
                        raise ValueError("Only local schema references are allowed")
                    stack.extend(item.values())
                elif isinstance(item, list):
                    stack.extend(item)
            Draft202012Validator.check_schema(row["schema"])
        split = row.setdefault("split", "dev")
        if split not in SPLITS or row["case_id"] in ids:
            raise ValueError(f"Row {index}: duplicate ID or invalid split")
        group = row.get("group") or row["case_id"]
        signature = fingerprint(
            [" ".join(row["input"].lower().split()), row["fixtures"]]
        )
        if signature in prompts or groups.setdefault(group, split) != split:
            raise ValueError(f"Row {index}: duplicate case or group crosses splits")
        ids.add(row["case_id"])
        prompts.add(signature)
        cases.append(row)
    return cases


def object_reply(text):
    text = text.strip()
    if text.startswith(chr(96) * 3):
        text = text.partition("\n")[2].removesuffix(chr(96) * 3).strip()
    result = json.loads(text)
    if not isinstance(result, dict):
        raise ValueError("Expected an object")
    return result


def validate_rubric(rubric):
    dimensions = rubric.get("dimensions")
    if not isinstance(dimensions, list) or not dimensions:
        raise ValueError("Rubric needs dimensions")
    ids = set()
    for d in dimensions:
        if not isinstance(d, dict) or not all(
            isinstance(d.get(k), str) and d[k].strip() for k in ("id", "fail", "pass")
        ):
            raise ValueError("Each dimension needs id, fail and pass anchors")
        if type(d.get("required", False)) is not bool:
            raise ValueError("required must be boolean")
        if (
            d["id"] in ids
            or type(d.get("weight")) not in (int, float)
            or not 0 < d["weight"] <= 1
        ):
            raise ValueError("Invalid dimension ID or weight")
        ids.add(d["id"])
    if not math.isclose(sum(d["weight"] for d in dimensions), 1, abs_tol=1e-6):
        raise ValueError("Weights must sum to one")
    if (
        type(rubric.get("threshold")) not in (int, float)
        or not 0 < rubric["threshold"] <= 1
    ):
        raise ValueError("Expected a passing threshold in (0,1]")
    return rubric


def grade_object(raw, rubric):
    grades = raw["grades"]
    if not isinstance(grades, dict) or set(grades) != {
        d["id"] for d in rubric["dimensions"]
    }:
        raise ValueError("Grade dimensions do not match rubric")
    score = 0.0
    hard_pass = True
    for d in rubric["dimensions"]:
        grade = grades[d["id"]]
        if type(grade.get("score")) not in (int, float) or not 0 <= grade["score"] <= 1:
            raise ValueError("Invalid dimension score")
        if not isinstance(grade.get("evidence"), str) or not grade["evidence"].strip():
            raise ValueError("Missing grade evidence")
        score += d["weight"] * grade["score"]
        if d.get("required") and grade["score"] < rubric["threshold"]:
            hard_pass = False
    return {
        "score": score,
        "passed": hard_pass and score >= rubric["threshold"],
        "grades": grades,
    }


def objective_checks(case, answer, artifact):
    checks = {
        "contains": all(x in answer for x in case["contains"]),
        "artifact_exists": not case.get("draft") or artifact is not None,
        "artifact_contains": all(x in (artifact or "") for x in case["file_contains"]),
    }
    if case.get("exact") is not None:
        checks["exact"] = answer.strip() == str(case["exact"]).strip()
    if case.get("schema"):
        from jsonschema import Draft202012Validator

        try:
            checks["schema"] = Draft202012Validator(case["schema"]).is_valid(
                json.loads(answer)
            )
        except (ValueError, TypeError):
            checks["schema"] = False
    return checks
