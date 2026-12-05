import asyncio
import csv
import json
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from src import config
from src.cli.main import app
from src.config import AppConfig, WorkerEntry
from src.evals import runner
from src.evals.datasets import load_cases
from src.evals.report import report
from src.evals.runner import judgment_key, trial_key
from src.leader.roles import apply_tool, execute
from src.memory.evidence import Evidence
from src.models.base import ModelResponse

RUBRIC = {
    "threshold": 0.75,
    "dimensions": [
        {
            "id": "accuracy",
            "weight": 1,
            "fail": "unsupported facts",
            "pass": "accurate supported facts",
            "required": True,
        }
    ],
}


def response(text, model="fixture"):
    return ModelResponse(
        text if isinstance(text, str) else json.dumps(text),
        model,
        prompt_tokens=8,
        completion_tokens=8,
        total_tokens=16,
        elapsed_s=0.01,
    )


def test_import_validates_duplicates_and_group_leakage(tmp_path):
    p = tmp_path / "eval.csv"
    with p.open("w") as f:
        w = csv.writer(f)
        w.writerow(["id", "operation", "input", "success", "group", "split"])
        w.writerow(["one", "writing", "first", "accurate", "project-x", "dev"])
        w.writerow(["two", "writing", "second", "accurate", "project-x", "holdout"])
    with pytest.raises(ValueError, match="group crosses"):
        load_cases(p, {"id": "case_id"})


def test_cli_eval_publish_route_and_rollback(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "state")
    cfg = AppConfig(
        workers_local=[
            WorkerEntry("baseline", strengths=["writing"]),
            WorkerEntry("candidate"),
        ]
    )
    monkeypatch.setattr("src.evals.cli.load_config", lambda: cfg)
    counts = {}
    invalid = {"once": True}

    def fake_adapter(cfg, name, trace, pool="runtime", limit=None):
        model = AsyncMock()

        async def chat(messages, **kwargs):
            counts[name] = counts.get(name, 0) + 1
            system = messages[0]["content"]
            if "Blind comparison" in system:
                pair = json.loads(messages[-1]["content"])
                return response(
                    {
                        "winner": "A" if pair["A"]["answer"] == "supported" else "B",
                        "evidence": "supported",
                    }
                )
            if "你是一个路由分类器" in system:
                return response(
                    {
                        "operation": "writing",
                        "preferred_skill": "writing",
                        "action": "delegate",
                    }
                )
            if system == runner.AUTHOR:
                return response(RUBRIC)
            if system == runner.JUDGE:
                if invalid.pop("once", False):
                    return response("malformed")
                good = json.loads(messages[-1]["content"])["answer"] == "supported"
                return response(
                    {
                        "grades": {
                            "accuracy": {
                                "score": int(good),
                                "evidence": "matches reference"
                                if good
                                else "omits facts",
                            }
                        }
                    }
                )
            return response("supported" if name == "candidate" else "unsupported")

        model.chat = chat
        return model

    monkeypatch.setattr(runner, "adapter", fake_adapter)
    monkeypatch.setattr("src.evals.analysis.adapter", fake_adapter)
    cli = CliRunner()

    def command(*args, expected=0):
        result = cli.invoke(app, ["eval", *args])
        assert result.exit_code == expected, (result.output, result.exception)
        return result.stdout.strip()

    file = tmp_path / "data.jsonl"
    cases = [
        {
            "case_id": f"{split}-{n}",
            "operation": "writing",
            "input": f"{split} article {n}",
            "success": "supported",
            "split": split,
        }
        for split in ("dev", "calibration", "holdout")
        for n in range(3)
    ]
    file.write_text("\n".join(map(json.dumps, cases)))
    did = command("import", str(file))
    rid = command("rubric", did, "writing", "candidate")

    def batch(split, expected=0):
        return command(
            "run",
            did,
            rid,
            "--workers",
            "baseline,candidate",
            "--judge",
            "candidate",
            "--split",
            split,
            "--repeats",
            "2",
            expected=expected,
        ).splitlines()[0]

    dev = batch("dev", 2)
    before = sum(counts.values())
    command("resume", dev)
    assert sum(counts.values()) == before + 1
    cal = batch("calibration")
    hold = batch("holdout")
    assert json.loads(command("report", dev))["workers"]["candidate"]["success"] == 1
    labels = tmp_path / "human.json"
    labels.write_text(
        json.dumps(
            [
                {"case_id": case, "worker": w, "trial": 0, "passed": w == "candidate"}
                for case in ("calibration-0", "calibration-1", "calibration-2")
                for w in ("candidate", "baseline")
            ]
        )
    )
    calibration = command("calibrate", cal, str(labels))
    before = json.loads(command("route", "writing", "personal", "--skills", "writing"))
    assert before["selected"] == "baseline"
    snap = command(
        "publish",
        dev,
        "personal",
        calibration,
        hold,
        "--min-cases",
        "3",
        "--min-success",
        "0.3",
    )
    selected = json.loads(
        command("route", "writing", "personal", "--skills", "writing")
    )
    assert selected == {"selected": "candidate", "snapshot": snap}
    assert (
        json.loads(command("route", "writing", "another", "--skills", "writing"))
        == before
    )
    assert (
        json.loads(
            command("route", "writing", "personal", "--skills", "writing", "--shadow")
        )["selected"]
        == "baseline"
    )
    assert (
        json.loads(command("route", "research", "personal", "--skills", "writing"))[
            "snapshot"
        ]
        is None
    )
    command("activate", "personal", "writing", "off")
    assert (
        json.loads(command("route", "writing", "personal", "--skills", "writing"))
        == before
    )
    command("activate", "personal", "writing", snap)
    pair_id = command("pair", hold, "holdout-0", "baseline", "candidate")
    assert json.loads(command("show", "pair", pair_id))["verdict"] == "candidate"
    comparison = json.loads(command("replay", hold, "personal"))["summary"]
    assert (
        comparison["policy"]["success"] == 1
        and comparison["fixed"]["baseline"]["success"] == 0
    )
    from src.leader.roles import deployment_key
    db = Evidence()
    old_key = deployment_key(cfg.workers_local[1], "writing")
    profile = db.current("personal", "writing")[1]
    assert profile["workers"][old_key]["lower"] >= 0.3
    baseline_key = deployment_key(cfg.workers_local[0], "writing")
    assert profile["workers"][baseline_key]["success"] == 0
    cfg.workers_local[1].revision = "new"
    assert deployment_key(cfg.workers_local[1], "writing") not in profile["workers"]
    assert (
        json.loads(command("route", "writing", "personal", "--skills", "writing"))[
            "selected"
        ]
        == "candidate"  # unmeasured text deployment outranks a known failure
    )
    with db.db() as conn:
        event = json.loads(conn.execute("SELECT body FROM events WHERE kind='route' ORDER BY seq DESC LIMIT 1").fetchone()[0])
    assert event["degraded"] and event["evidence_status"] == "unmeasured"
    assert "尚未评测" in event["notice"]
    assert next(c for c in event["candidates"] if c["model"] == "candidate")["rank"][0] == 0
    assert profile["workers"][old_key]["lower"] >= 0.3
    backup = tmp_path / "backup.sqlite"
    command("backup", str(backup))
    assert Evidence(backup).current("personal", "writing")[0] == snap
    new_home = tmp_path / "restored"
    restored = command("restore", str(backup), str(new_home))
    assert Evidence(restored).current("personal", "writing")[0] == snap


def test_artifact_objective_fails_for_claim_only(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "state")
    cfg = AppConfig(workers_local=[WorkerEntry("a"), WorkerEntry("b")])
    db = Evidence()
    case = {
        "case_id": "c",
        "input": "Write the changelog",
        "operation": "changelog",
        "split": "dev",
        "success": "writes file",
        "fixtures": {"history.txt": "sha-123 fixed budget"},
        "draft": "changes.md",
        "contains": [],
        "file_contains": ["sha-123"],
    }
    ds = db.save("dataset", [case])
    rb = db.save("rubric", {"dataset": ds, "operation": "changelog", "spec": RUBRIC})
    run = runner.make_run(db, cfg, ds, rb, ["a", "b"], "a", "dev", 1, 42)

    def factory(cfg, model, *args):
        worker = AsyncMock()

        async def chat(messages, **kwargs):
            if messages[0]["content"] == runner.JUDGE:
                return response(
                    {
                        "grades": {
                            "accuracy": {"score": 1, "evidence": "sha-123 in artifact"}
                        }
                    }
                )
            if model == "b" or len(messages) > 5:
                return response("done")
            if len(messages) == 2:
                return response({"tool": "read_file", "args": {"path": "history.txt"}})
            return response(
                {
                    "tool": "write_draft",
                    "args": {"path": "changes.md", "content": messages[-1]["content"]},
                }
            )

        worker.chat = chat
        return worker

    monkeypatch.setattr(runner, "adapter", factory)
    asyncio.run(runner.run_matrix(db, cfg, run))
    result = report(db, run)
    assert result["workers"]["a"]["success"] == 1
    assert result["workers"]["b"]["success"] == 0
    assert not (tmp_path / "changes.md").exists()


def test_scoped_artifacts_and_idempotency(tmp_path):
    (tmp_path / "docs").mkdir()
    approved = "docs/output.md"
    args = {"path": approved, "content": "v1"}
    apply_tool("write_draft", args, tmp_path, approved)
    apply_tool("write_draft", args, tmp_path, approved)
    with pytest.raises(ValueError, match="different"):
        apply_tool("write_draft", {**args, "content": "v2"}, tmp_path, approved)
    with pytest.raises(ValueError):
        apply_tool(
            "write_draft", {"path": "other.md", "content": "x"}, tmp_path, approved
        )
    (tmp_path / "link").symlink_to(tmp_path / "docs", target_is_directory=True)
    for bad in ("link/output.md", "../outside", ".git/config"):
        with pytest.raises(ValueError):
            apply_tool("read_file", {"path": bad}, tmp_path, None)


def test_budget_reservations_are_atomic_across_connections(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    db = Evidence(tmp_path / "ledger.db")

    def book(i):
        try:
            return db.reserve("runtime", str(i), 0.6, 1)
        except ValueError:
            return None

    with ThreadPoolExecutor() as pool:
        accepted = [key for key in pool.map(book, range(5)) if key]
    assert len(accepted) == 1
    db.settle(accepted[0], 0.15)
    assert db.remaining("runtime", 1) == pytest.approx(0.85)
    assert db.remaining("eval", 1) == 1


def test_budget_deferred_trial_can_resume_without_poisoning_profile(
    tmp_path, monkeypatch
):
    from src.memory.evidence import DispatchBlocked

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    db = Evidence()
    cfg = AppConfig(workers_local=[WorkerEntry("w")])
    case = {
        "case_id": "c",
        "input": "hello",
        "operation": "writing",
        "split": "dev",
        "success": "greet",
        "fixtures": {},
        "contains": [],
        "file_contains": [],
    }
    dataset = db.save("dataset", [case])
    rubric = db.save(
        "rubric", {"dataset": dataset, "operation": "writing", "spec": RUBRIC}
    )
    rid = runner.make_run(db, cfg, dataset, rubric, ["w"], "w", "dev", 1, 1)
    model = AsyncMock()
    model.chat.side_effect = [
        DispatchBlocked("budget"),
        response("hello"),
        response({"grades": {"accuracy": {"score": 1, "evidence": "hello"}}}),
    ]
    monkeypatch.setattr(runner, "adapter", lambda *a: model)
    asyncio.run(runner.run_matrix(db, cfg, rid))
    assert len(report(db, rid)["missing"]) == 1
    asyncio.run(runner.run_matrix(db, cfg, rid))
    assert report(db, rid)["workers"]["w"]["success"] == 1


def test_agent_revision_changes_deployment_scope(tmp_path, monkeypatch):
    from src.leader.roles import deployment_key, role_for

    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    spec = {
        "roles": {
            "release_writer": {
                "prompt": "Summarize only supplied facts",
                "tools": ["read_file"],
            }
        },
        "operations": {"release_note": "release_writer"},
    }
    path = tmp_path / "agents.json"
    path.write_text(json.dumps(spec))
    worker = WorkerEntry("model")
    first = deployment_key(worker, "release_note")
    assert role_for("release_note") == "release_writer"
    spec["roles"]["release_writer"]["prompt"] += " and cite sources"
    path.write_text(json.dumps(spec))
    assert deployment_key(worker, "release_note") != first
