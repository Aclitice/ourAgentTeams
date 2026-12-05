"""Named, resumable evaluation workflow with editable rubrics and human labels."""
import json
import os
import re
from pathlib import Path

import typer

from src import config
from src.cli.coro import run_coro
from src.evals.datasets import load_cases, validate_rubric
from src.evals.report import calibrate, publish, report
from src.evals.runner import author, make_run, run_matrix, required, trials, trial_key, judgment_key, lock
from src.memory.evidence import Evidence


def wizard(name: str, file: Path | None = None, author_model: str | None = None,
           workers: str | None = None, judge: str | None = None,
           run: bool = False, project: str | None = None, operation: str | None = None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", name):
        raise typer.BadParameter("实验名仅允许字母、数字、下划线和连字符")
    db, cfg = Evidence(), config.load_config()
    directory = config.DATA_DIR / "experiments" / name
    path = directory / "experiment.json"
    with lock(db, ["experiment", name]):
        if path.exists():
            if file or author_model or workers or judge:
                raise typer.BadParameter("实验已存在；使用新名称创建不同条件的实验")
            manifest = json.loads(path.read_text())
        else:
            if not (file and author_model and workers and judge):
                raise typer.BadParameter("首次运行需要 --file、--author、--workers 和 --judge")
            cases = load_cases(file)
            dataset = db.save("dataset", cases)
            directory.mkdir(parents=True, exist_ok=True)
            manifest = dict(dataset=dataset, workers=[w.strip() for w in workers.split(",") if w.strip()],
                            judge=judge, author=author_model, operations={})
            for index, op in enumerate(sorted({c["operation"] for c in cases}), 1):
                rid = run_coro(author(db, cfg, dataset, author_model, op))
                rubric_file = directory / f"rubric-{index}.json"
                rubric_file.write_text(json.dumps(required(db, "rubric", rid)["spec"], ensure_ascii=False, indent=2))
                manifest["operations"][op] = dict(rubric_file=rubric_file.name, labels_file=f"labels-{index}.json", runs={})
            save(path, manifest)
        if run:
            for op, experiment in manifest["operations"].items():
                rubric = validate_rubric(json.loads((directory / experiment["rubric_file"]).read_text()))
                rid = db.save("rubric", dict(dataset=manifest["dataset"], operation=op,
                                             author="human-reviewed", spec=rubric))
                for split in ("dev", "calibration", "holdout"):
                    run_id = make_run(db, cfg, manifest["dataset"], rid, manifest["workers"], manifest["judge"], split, 1, 19)
                    experiment["runs"][split] = run_id
                    save(path, manifest)
                    typer.echo(f"{op} / {split}: {run_id}")
                    run_coro(run_matrix(db, cfg, run_id, jobs=1, timeout=cfg.monitor.timeout_threshold_s))
                    result = report(db, run_id)
                    if result["missing"]:
                        typer.echo("尚有缺失试验/评分，再次 --run 可继续。")
                        raise typer.Exit(2)
                cal = required(db, "run", experiment["runs"]["calibration"])
                rows, labels = [], []
                for cid, w, n in trials(cal):
                    aid = trial_key(cal, cid, w, n)
                    rows.append(dict(case_id=cid, worker=w, trial=n, attempt=db.get("attempt", aid),
                                     judgment=db.get("judgment", judgment_key(cal, aid))))
                    labels.append(dict(case_id=cid, worker=w, trial=n, passed=None))
                review_file = directory / (Path(experiment["labels_file"]).stem + "-review.jsonl")
                review_file.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows))
                label_file = directory / experiment["labels_file"]
                if not label_file.exists() or experiment.get("labels_run") != experiment["runs"]["calibration"]:
                    if label_file.exists():
                        label_file.rename(label_file.with_name(label_file.stem + "-" + experiment["labels_run"] + ".json"))
                    label_file.write_text(json.dumps(labels, indent=2))
                experiment["labels_run"] = experiment["runs"]["calibration"]
                save(path, manifest)
        if project:
            if operation is None and len(manifest["operations"]) == 1:
                operation = next(iter(manifest["operations"]))
            if operation not in manifest["operations"]:
                raise typer.BadParameter("指定 --operation，按操作逐项发布")
            experiment = manifest["operations"][operation]
            if not all(s in experiment["runs"] for s in ("dev", "calibration", "holdout")):
                raise typer.BadParameter("请先 --run 完成三个分区")
            labels = json.loads((directory / experiment["labels_file"]).read_text())
            if any(type(r.get("passed")) is not bool for r in labels):
                raise typer.BadParameter("请先审阅并把 labels 文件的 passed 填为 true/false")
            cal = calibrate(db, experiment["runs"]["calibration"], labels)
            snapshot = publish(db, experiment["runs"]["dev"], project, cal, experiment["runs"]["holdout"])
            typer.echo(f"已发布 {operation}: {snapshot}")
        typer.echo(f"实验：{name}\n目录：{directory}")
        for op, experiment in manifest["operations"].items():
            typer.echo(f"{op}: 审阅细则 {directory / experiment['rubric_file']}")
            for split, rid in experiment["runs"].items():
                result = report(db, rid)
                typer.echo(json.dumps({"split": split, "run": rid, "workers": result["workers"], "missing": result["missing"]}, ensure_ascii=False))
        typer.echo(f"下一步：审阅/修改细则后 eval wizard {name} --run；完成后填写 labels 文件，再用 --publish PROJECT 发布。默认独立来源门槛不会降低。")


def save(path, manifest):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    os.replace(temporary, path)
