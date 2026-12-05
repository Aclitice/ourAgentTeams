"""Paired, case-clustered statistics; only an explicit publish changes routing."""
import itertools
import math
import random
import statistics
from collections import defaultdict

from src.evals.runner import judgment_key, required, trial_key, trials
from src.memory.evidence import fingerprint


def percentile(items, p):
    return sorted(items)[max(0, math.ceil(len(items) * p) - 1)] if items else None


def interval(values):
    if not values:
        return None
    rng = random.Random(19)
    # Resample cases, never individual repeated trials.
    samples = [statistics.mean(rng.choices(values, k=len(values))) for _ in range(500)]
    return [percentile(samples, 0.025), percentile(samples, 0.975)]


def report(db, run_id):
    run = required(db, "run", run_id)
    sources = {c["case_id"]: c.get("group") or c["case_id"]
               for c in required(db, "dataset", run["dataset"])}
    rows = defaultdict(list)
    missing = []
    for case, w, n in trials(run):
        aid = trial_key(run, case, w, n)
        attempt = db.get("attempt", aid)
        judgment = db.get("judgment", judgment_key(run, aid))
        if not attempt or (attempt["status"] == "ok" and not judgment):
            missing.append([case, w, n])
            continue
        rows[w].append((case, n, attempt, judgment or {"passed": False, "score": 0}))
    stats, rates = {}, {}
    for w, group in rows.items():
        cases = defaultdict(list)
        for case, _, _, grade in group:
            cases[case].append(grade["passed"])
        groups = defaultdict(list)
        for cid, values in cases.items():
            groups[sources[cid]].append(statistics.mean(values))
        rates[w] = {k: statistics.mean(v) for k, v in groups.items()}
        vals = list(rates[w].values())
        success = statistics.mean(vals)
        n = len(vals)
        # Wilson-style conservative lower bound using the independent case count.
        z = 1.96
        lower = (
            success
            + z * z / (2 * n)
            - z * math.sqrt(success * (1 - success) / n + z * z / (4 * n * n))
        ) / (1 + z * z / n)
        costs = [r[2]["cost"] for r in group if r[2]["cost"] is not None]
        durations = [r[2]["elapsed"] for r in group]
        passed = sum(r[3]["passed"] for r in group)
        dimensions = defaultdict(list)
        errors = defaultdict(int)
        for _, _, attempt, grade in group:
            if attempt["status"] != "ok":
                errors[attempt["status"]] += 1
            for dim, value in grade.get("grades", {}).items():
                dimensions[dim].append(value["score"])
        stats[w] = dict(
            dimensions={k: statistics.mean(v) for k, v in dimensions.items()},
            errors=dict(errors),
            coverage=len(group) / (len(run["cases"]) * run["repeats"]),
            cases=len(cases),
            independent_groups=n,
            trials=len(group),
            success=success,
            lower=max(0, lower),
            first_pass=statistics.mean([r[3]["passed"] for r in group if r[1] == 0])
            if any(r[1] == 0 for r in group)
            else None,
            consistent=sum(all(v) for v in cases.values()) / len(cases),
            score=statistics.mean(r[3]["score"] for r in group),
            failures=sum(r[2]["status"] != "ok" for r in group),
            unknown_costs=len(group) - len(costs),
            cost=sum(costs),
            cost_per_success=sum(costs) / passed
            if passed and len(costs) == len(group)
            else None,
            p50=percentile(durations, 0.5),
            p95=percentile(durations, 0.95),
            ci=interval(vals),
        )
    pairs = []
    for a, b in itertools.combinations(stats, 2):
        common = sorted(rates[a].keys() & rates[b].keys())
        delta = [rates[a][c] - rates[b][c] for c in common]
        pairs.append(
            dict(
                a=a,
                b=b,
                paired_groups=len(common),
                paired_cases=len({r[0] for r in rows[a]} & {r[0] for r in rows[b]}),
                delta=statistics.mean(delta) if delta else None,
                ci=interval(delta),
            )
        )
    return dict(
        run=run_id,
        operation=run["operation"],
        split=run["split"],
        missing=missing,
        workers=stats,
        pairs=pairs,
    )


def calibrate(db, run_id, labels):
    run = required(db, "run", run_id)
    if run["split"] != "calibration":
        raise ValueError("Use a dedicated calibration split")
    comparisons = []
    identities = set()
    for label in labels:
        case, w, n = label["case_id"], label["worker"], label["trial"]
        if (
            (case, w, n) in identities
            or case not in run["cases"]
            or type(n) is not int
            or not 0 <= n < run["repeats"]
        ):
            raise ValueError("Duplicate or unknown labeled trial")
        identities.add((case, w, n))
        if type(label["passed"]) is not bool:
            raise ValueError("Human label must be true/false")
        aid = trial_key(run, case, w, n)
        grade = required(db, "judgment", judgment_key(run, aid))
        comparisons.append((label["passed"], grade["passed"]))
    if {a for a, b in comparisons} != {True, False}:
        raise ValueError("Calibration needs human positive and negative labels")
    sources = {c["case_id"]: c.get("group") or c["case_id"]
               for c in required(db, "dataset", run["dataset"])}
    grouped = defaultdict(list)
    for label, comparison in zip(labels, comparisons):
        grouped[sources[label["case_id"]]].append(comparison)
    result = dict(
        statistics_version="source-groups-v1",
        run=run_id,
        labels=fingerprint(labels),
        n=len(labels),
        independent_cases=len(grouped),
        independent_groups=len(grouped),
        agreement=statistics.mean(statistics.mean(a == b for a, b in group) for group in grouped.values()),
        false_pass=statistics.mean(statistics.mean(b for a, b in group if not a)
                                   for group in grouped.values() if any(not a for a, b in group)),
        false_reject=statistics.mean(statistics.mean(not b for a, b in group if a)
                                     for group in grouped.values() if any(a for a, b in group)),
    )
    result["human_labels"] = labels
    return db.save("calibration", result)


def publish(
    db,
    run_id,
    project,
    calibration,
    holdout,
    min_cases=10,
    min_success=0.5,
    min_agreement=0.8,
    baseline=None,
    noninferiority=0.02,
    min_saving=0.0,
):
    run = required(db, "run", run_id)
    cal = required(db, "calibration", calibration)
    verified = required(db, "run", holdout)
    calibration_run = required(db, "run", cal["run"])
    if (
        min_cases < 1
        or not 0 <= min_success <= 1
        or not 0 <= min_agreement <= 1
        or run["split"] != "dev"
        or verified["split"] != "holdout"
        or len(run["workers"]) < 2
    ):
        raise ValueError("Require development, holdout, and two distinct candidates")
    if any(
        other[k] != run[k]
        for other in (verified, calibration_run)
        for k in ("dataset", "rubric", "judge_version", "operation", "workers")
    ):
        raise ValueError("Calibration and holdout must match the candidate experiment")
    if (
        cal.get("statistics_version") != "source-groups-v1"
        or cal.get("independent_groups", 0) < min_cases
        or cal["agreement"] < min_agreement
        or cal["false_pass"] > 0.2
    ):
        raise ValueError("Judge calibration gate failed")
    dev, test = report(db, run_id), report(db, holdout)
    if dev["missing"] or test["missing"]:
        raise ValueError("Complete every trial and valid judgment before publishing")
    if any(
        m["independent_groups"] < min_cases
        for results in [dev, test]
        for m in results["workers"].values()
    ):
        raise ValueError("Insufficient independent cases")
    eligible = [
        w
        for w, m in dev["workers"].items()
        if m["lower"] >= min_success and m["cost_per_success"] is not None
    ]
    if not eligible:
        raise ValueError("No eligible candidate meets quality and cost gates")
    winner = min(
        eligible,
        key=lambda w: (
            dev["workers"][w]["cost_per_success"],
            -dev["workers"][w]["lower"],
            dev["workers"][w]["p95"],
        ),
    )
    if test["workers"][winner]["lower"] < min_success or test["workers"][winner]["cost_per_success"] is None:
        raise ValueError("Selected candidate failed the holdout gate")
    comparison = None
    if baseline is not None:
        if (
            baseline not in run["workers"]
            or noninferiority < 0
            or not 0 <= min_saving <= 1
        ):
            raise ValueError("Invalid fixed baseline or release tolerance")
        pair = next(
            (p for p in test["pairs"] if {p["a"], p["b"]} == {baseline, winner}), None
        )
        lower = (
            0
            if winner == baseline
            else (pair["ci"][0] if pair["a"] == winner else -pair["ci"][1])
        )
        old_cost = test["workers"][baseline]["cost_per_success"]
        new_cost = test["workers"][winner]["cost_per_success"]
        quality_gain = (
            lower > 0
            and new_cost is not None
            and (old_cost is None or new_cost <= old_cost)
        )
        saving = (
            (1 - new_cost / old_cost) if old_cost and new_cost is not None else None
        )
        if not quality_gain and not (
            lower >= -noninferiority and saving is not None and saving >= min_saving
        ):
            raise ValueError(
                "Held-out paired quality/cost improvement did not reach release targets"
            )
        comparison = {
            "baseline": baseline,
            "candidate": winner,
            "quality_delta_lower": lower,
            "cost_saving": saving,
        }
    workers = {
        run["workers"][w]: {
            **m,
            "lower": min(m["lower"], test["workers"][w]["lower"]),
            "cost_per_success": max(m["cost_per_success"], test["workers"][w]["cost_per_success"])
            if m["cost_per_success"] is not None and test["workers"][w]["cost_per_success"] is not None else None,
            "holdout": test["workers"][w],
        }
        for w, m in dev["workers"].items()
    }
    snap = db.save(
        "snapshot",
        dict(
            project=project,
            statistics_version="source-groups-v1",
            operation=run["operation"],
            run=run_id,
            holdout=holdout,
            calibration=calibration,
            workers=workers,
            min_success=min_success,
            comparison=comparison,
        ),
    )
    db.activate(project, run["operation"], snap)
    return snap
