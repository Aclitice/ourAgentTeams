"""Validate an already installed wheel from outside the checkout with real local models.

python scripts/acceptance_install.py --python /tmp/fresh/bin/python --output /tmp/new-run
No mock responses, no precomputed plan, no injected runtime dependencies.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", required=True, help="Python from a fresh venv with the wheel installed")
    parser.add_argument("--output", required=True)
    parser.add_argument("--provider", choices=["ollama", "openai-compatible", "both"], default="both")
    parser.add_argument("--model", help="Override the model for a single-provider qualification run")
    args = parser.parse_args()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    results = []
    for provider, model, endpoint in [("ollama", "qwen3.5:4b", "http://127.0.0.1:11434"),
                                       ("openai-compatible", "qwen3.5:4b", "http://127.0.0.1:11434/v1")]:
        if args.provider not in (provider, "both"):
            continue
        model = args.model or model
        case = output / provider
        case.mkdir()
        env = {**os.environ, "OURAGENTTEAMS_HOME": str(case / "home"), "OURAGENTTEAMS_LOCAL_ONLY": "1"}
        env.pop("PYTHONPATH", None)
        records = []
        def run(*words, limit=660):
            cmd = [args.python, "-m", "src.cli.main", *words]
            started = time.monotonic()
            result = subprocess.run(cmd, env=env, cwd=case, capture_output=True, text=True, timeout=limit)
            record = {"command": cmd, "exit": result.returncode, "seconds": round(time.monotonic()-started, 2),
                      "stdout": result.stdout, "stderr": result.stderr}
            records.append(record)
            (case / "commands.json").write_text(json.dumps(records, ensure_ascii=False, indent=2))
            if result.returncode:
                raise RuntimeError(f"{provider} {words[0]} failed: see {case / 'commands.json'}")
            return result
        run("init", "--configure-only", "--yes", "--provider", provider, "--model", model, "--base-url", endpoint, "--timeout", "180",
            *(["--reasoning-effort", "none"] if provider == "openai-compatible" else []))
        diagnostic = json.loads(run("doctor", "--infer", "--timeout", "180", "--json").stdout)
        assert diagnostic["ok"] and diagnostic["models"][0]["inference_measured"]
        if provider == "ollama":
            run("config", "update-worker", model, "--detect-revision")
        work = case / "work"
        work.mkdir()
        (work / "facts.txt").write_text("abc123: 修复预算重复预留。\ndef456: 新增项目偏好隔离。\n", encoding="utf-8")
        contract = {"checks": [{"kind": "contains", "value": "abc123"}, {"kind": "contains", "value": "def456"},
                               {"kind": "max_lines", "value": 6}],
                    "criteria": ["草稿保留 abc123 和 def456 两个提交号。", "仅依据 facts.txt 的两条事实写中文发布说明。"]}
        (work / "acceptance.json").write_text(json.dumps(contract, ensure_ascii=False), encoding="utf-8")
        run("start", "读取 facts.txt，将两条简洁中文发布说明保存到 release.md，保留对应提交号，只使用材料中的事实。",
            "--workspace", str(work), "--draft", "release.md", "--acceptance", str(work / "acceptance.json"),
            "--no-watchdog", "--max-seconds", "600", "--max-rounds", "2")
        path = next((case / "home/data/sessions").glob("*/state.json"))
        snapshot = json.loads(path.read_text())
        assert snapshot["state"] == snapshot["goal"]["phase"] == "delivered"
        assert snapshot["subtasks"] and all(s["status"] == "completed" for s in snapshot["subtasks"])
        draft = work / snapshot["draft"]
        content = draft.read_text()
        assert "abc123" in content and "def456" in content and len(content.splitlines()) <= 6
        digest = hashlib.sha256(draft.read_bytes()).hexdigest()
        calls = snapshot["goal"]["calls"]
        run("resume", snapshot["session_id"])
        restored = json.loads(path.read_text())
        assert restored["goal"]["calls"] == calls and hashlib.sha256(draft.read_bytes()).hexdigest() == digest
        result = {"provider": provider, "model": model, "diagnostic": diagnostic, "commands": records,
                  "snapshot": snapshot, "draft": content, "sha256": digest, "resume_no_extra_calls": True}
        results.append(result)
        (output / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"provider": provider, "state": snapshot["state"], "calls": calls, "sha256": digest}), flush=True)


if __name__ == "__main__":
    main()
