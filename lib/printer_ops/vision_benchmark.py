"""Auditable print-vision evaluation. Unknown predictions are not healthy observations."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any


def audit_splits(rows: Sequence[dict[str, Any]]) -> dict[str, int]:
    groups: dict[str, str] = {}
    images: dict[str, str] = {}
    for row in rows:
        split = row["split"]
        if split not in ("train", "validation", "test") or not row.get("source"):
            raise ValueError("split/source is missing or invalid")
        for field, seen, label in [
            ("group", groups, "group"),
            ("sha256", images, "image"),
        ]:
            key = row.get(field)
            if not key:
                raise ValueError(f"missing {label} identity")
            if key in seen and seen[key] != split:
                raise ValueError(f"{label} leakage across splits: {key}")
            seen[key] = split
    return {"frames": len(rows), "groups": len(groups), "images": len(images)}


def wilson(success: int, total: int) -> list[float] | None:
    if not total:
        return None
    z = 1.959963984540054
    p, scale = success / total, 1 + z * z / total
    center = (p + z * z / (2 * total)) / scale
    radius = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / scale
    return [max(0.0, center - radius), min(1.0, center + radius)]


def _valid(score: float | None) -> bool:
    return score is not None and math.isfinite(score)


def classification_metrics(
    labels: Sequence[int], scores: Sequence[float | None], threshold: float
) -> dict[str, Any]:
    if len(labels) != len(scores) or not math.isfinite(threshold):
        raise ValueError("aligned labels/scores and finite threshold required")
    if any(y not in (0, 1) for y in labels):
        raise ValueError("binary labels required")
    tp = fp = tn = fn = missing = 0
    for y, score in zip(labels, scores, strict=True):
        known = _valid(score)
        missing += not known
        alarm = known and float(score) >= threshold  # type: ignore[arg-type]
        tp += bool(y and alarm)
        fn += bool(y and not alarm)
        fp += bool(not y and alarm)
        tn += bool(not y and not alarm)
    return {
        "n": len(labels),
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "unavailable": missing,
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / (tp + fn) if tp + fn else None,
        "fpr": fp / (fp + tn) if fp + tn else None,
        "coverage": (len(labels) - missing) / len(labels) if labels else None,
        "recall_interval95": wilson(tp, tp + fn),
        "fpr_interval95": wilson(fp, fp + tn),
    }


def select_threshold(
    labels: Sequence[int], scores: Sequence[float], *, max_fpr: float
) -> float:
    if not labels or len(labels) != len(scores) or not 0 <= max_fpr <= 1:
        raise ValueError("nonempty aligned validation set and FPR in [0,1] required")
    negatives = sorted(
        s for y, s in zip(labels, scores, strict=True) if y == 0 and _valid(s)
    )
    if not negatives:
        raise ValueError("validation needs healthy observations")
    budget = int(len(negatives) * max_fpr)
    return math.nextafter(negatives[max(0, len(negatives) - budget - 1)], math.inf)


def _healthy_elapsed(
    previous: dict[str, Any] | None, row: dict[str, Any], t: float
) -> float:
    if not math.isfinite(t) or (previous and t <= previous["time"]):
        raise ValueError("sequence time must be finite and strictly increasing")
    if previous and not previous["failure"] and not row["failure"]:
        return t - previous["time"]
    return 0.0


def sequence_metrics(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    events = detected = false_alarms = 0
    delays: list[float] = []
    onset: float | None = None
    healthy_s = 0.0
    previous: dict[str, Any] | None = None
    found = False
    for row in rows:
        t = float(row["time"])
        healthy_s += _healthy_elapsed(previous, row, t)
        if row["failure"] and (previous is None or not previous["failure"]):
            events += 1
            onset, found = t, False
        if row["failure"] and row["alarm"] and not found:
            detected += 1
            assert onset is not None
            delays.append(t - onset)
            found = True
        if (
            not row["failure"]
            and row["alarm"]
            and (previous is None or not previous["alarm"] or previous["failure"])
        ):
            false_alarms += 1
        previous = row
    return {
        "events": events,
        "detected_events": detected,
        "missed_events": events - detected,
        "delays_s": delays,
        "healthy_hours": healthy_s / 3600.0,
        "false_alarm_episodes": false_alarms,
        "false_alarms_per_healthy_hour": false_alarms / (healthy_s / 3600.0)
        if healthy_s
        else None,
    }


def fit_logistic(x: Any, y: Any, l2: float = 0.05) -> dict[str, Any]:
    import numpy as np
    from scipy.optimize import minimize
    from scipy.special import expit

    x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    if (
        x.ndim != 2
        or len(x) != len(y)
        or set(y) != {0.0, 1.0}
        or not np.isfinite(x).all()
    ):
        raise ValueError("finite feature matrix and both classes required")
    sample = np.where(y == 1, 0.5 / y.mean(), 0.5 / (1 - y.mean()))

    def objective(theta: Any) -> tuple[float, Any]:
        z = x @ theta[:-1] + theta[-1]
        loss = (sample * (np.logaddexp(0, z) - y * z)).mean() + l2 * np.dot(
            theta[:-1], theta[:-1]
        ) / 2
        residual = sample * (expit(z) - y) / len(y)
        grad = np.r_[x.T @ residual + l2 * theta[:-1], residual.sum()]
        return float(loss), grad

    result = minimize(
        objective,
        np.zeros(x.shape[1] + 1),
        jac=True,
        method="L-BFGS-B",
        options={"maxiter": 500},
    )
    if not result.success:
        raise ValueError(f"fit did not converge: {result.message}")
    return {
        "weights": result.x[:-1].tolist(),
        "bias": float(result.x[-1]),
        "l2": l2,
        "training_rows": len(y),
        "training_positives": int(y.sum()),
        "converged": True,
        "deployment_approved": False,
    }


def predict_logistic(model: dict[str, Any], x: Any) -> Any:
    import numpy as np
    from scipy.special import expit

    return expit(np.asarray(x) @ np.asarray(model["weights"]) + model["bias"])
