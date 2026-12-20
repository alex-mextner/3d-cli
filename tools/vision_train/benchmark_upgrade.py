"""Local public-data experiment; no uploads or model promotion. Run with --data and --out."""

from __future__ import annotations
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "lib"))
import cv2  # noqa: E402 — explicit repository bootstrap above
import numpy as np  # noqa: E402 — explicit repository bootstrap above
from printer_ops.vision_benchmark import (  # noqa: E402 — repository bootstrap
    audit_splits,
    classification_metrics,
    fit_logistic,
    predict_logistic,
    select_threshold,
)
from vision_detect import ObicoScorer, FrameScorer, ensure_model  # noqa: E402 — repository bootstrap
from vision_verify import ClipVerifier, ensure_clip  # noqa: E402 — repository bootstrap


def _initial_splits(rows):
    changes = []
    for row in rows:
        old = row["split"]
        if row["group"] == "u1-idle":
            row["split"] = "test"
        if row["group"] == "u1-print-c":
            row["split"] = "validation"
        if row["split"] != old:
            changes.append(
                {
                    "id": row["sha256"],
                    "from": old,
                    "to": row["split"],
                    "reason": "whole-print isolation",
                }
            )
    return changes


def _reassign_group(rows, connected, split, changes):
    for r in rows:
        if r["group"] in connected and r["split"] != split:
            changes.append(
                {
                    "id": r["sha256"],
                    "from": r["split"],
                    "to": split,
                    "reason": "duplicate-linked whole print",
                }
            )
            r["split"] = split


def _join_duplicates(rows, changes):
    # Exact duplicates join whole groups, rather than merely deleting one leaked frame.
    by_hash = {}
    for r in rows:
        by_hash.setdefault(r["sha256"], []).append(r)
    rank = {"train": 0, "validation": 1, "test": 2}
    for duplicates in by_hash.values():
        if len(duplicates) < 2:
            continue
        if len({r["label"] for r in duplicates}) != 1:
            raise ValueError("conflicting duplicate labels")
        connected = {r["group"] for r in duplicates}
        split = max((r["split"] for r in rows if r["group"] in connected), key=rank.get)
        _reassign_group(rows, connected, split, changes)


def prepare_dataset(args):
    rows = [
        json.loads(line)
        for line in (args.data / "manifest.jsonl").read_text().splitlines()
    ]
    rows.sort(key=lambda r: (r["source"], r["sha256"]))
    changes = _initial_splits(rows)
    _join_duplicates(rows, changes)
    rows = list({r["sha256"]: r for r in rows}.values())
    rows.sort(key=lambda r: (r["source"], r["sha256"]))
    audit = audit_splits(rows)
    (args.out / "evaluation-manifest.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n"
    )
    (args.out / "split-adjustments.json").write_text(json.dumps(changes, indent=2))
    return rows, audit, changes


def extract_features(args, rows):
    verifier = ClipVerifier(ensure_clip(fetch=False), threads=2)
    scorer = FrameScorer(ObicoScorer(ensure_model(fetch=False), threads=2), verifier)
    cache = args.out / "features.npz"
    identity = hashlib.sha256("".join(r["sha256"] for r in rows).encode()).hexdigest()
    if cache.exists():
        saved = np.load(cache, allow_pickle=False)
        if str(saved["identity"]) != identity:
            raise ValueError("feature cache identity mismatch")
        features, raw, verified, elapsed = (
            saved["features"],
            saved["raw"],
            saved["verified"],
            saved["elapsed"],
        )
    else:
        emb = []
        raw = []
        verified = []
        elapsed = []
        for i, row in enumerate(rows):
            b = Path(row["path"]).read_bytes()
            if hashlib.sha256(b).hexdigest() != row["sha256"]:
                raise ValueError("pixel hash mismatch")
            image = cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_COLOR)
            t = time.perf_counter()
            score = scorer.score_bgr(image)
            vector = verifier.embed([image])[0]
            elapsed.append(time.perf_counter() - t)
            emb.append(vector)
            raw.append(score.p)
            verified.append(score.q)
            if i % 50 == 0:
                print("scored", i + 1, "/", len(rows), flush=True)
        features = np.asarray(emb)
        raw = np.asarray(raw)
        verified = np.asarray(verified)
        elapsed = np.asarray(elapsed)
        np.savez_compressed(
            cache,
            features=features,
            raw=raw,
            verified=verified,
            elapsed=elapsed,
            identity=identity,
        )
    return features, raw, verified, elapsed, identity, verifier, scorer


def fit_candidate(args, rows, features, identity):
    labels = np.array([int(r["label"] == "spaghetti") for r in rows])
    train = np.array([r["split"] == "train" for r in rows])
    val = np.array([r["split"] == "validation" for r in rows])
    test = np.array([r["split"] == "test" for r in rows])
    # Training only, fixed regularization. No parameters selected using held-out test outcomes.
    head = fit_logistic(features[train], labels[train], l2=0.01)
    probability = predict_logistic(head, features)
    threshold = select_threshold(
        labels[val].tolist(), probability[val].tolist(), max_fpr=0.01
    )
    head.update(
        feature_model="clip-vit-b32-vision-fp16-d15189d",
        dataset_sha256=identity,
        threshold=threshold,
        split_rule="whole print/profile; validation-only threshold",
        deployment_approved=False,
    )
    (args.out / "candidate-head.json").write_text(json.dumps(head, indent=2))
    return head, probability, labels, train, val, test, threshold


def real_metrics(
    rows,
    audit,
    changes,
    identity,
    elapsed,
    labels,
    train,
    val,
    test,
    raw,
    verified,
    probability,
    threshold,
):
    result = {
        "audit": audit,
        "split_adjustments": len(changes),
        "dataset_sha256": identity,
        "latency_s": {
            "median": float(np.median(elapsed)),
            "p95": float(np.percentile(elapsed, 95)),
        },
        "splits": {},
        "per_source_test": {},
        "stress": {},
        "promoted": False,
        "limitation": "Frame metrics only. Source/profile grouping does not certify independence of all near duplicates. No print-hour or real event latency inferred from isolated photos.",
    }
    for name, mask in [("train", train), ("validation", val), ("test", test)]:
        y = labels[mask].tolist()
        result["splits"][name] = {
            "n": int(mask.sum()),
            "groups": len({r["group"] for r, m in zip(rows, mask, strict=True) if m}),
            "obico_raw": classification_metrics(y, raw[mask].tolist(), 0.38),
            "obico_clip": classification_metrics(y, verified[mask].tolist(), 0.38),
            "candidate": classification_metrics(
                y, probability[mask].tolist(), threshold
            ),
        }
    for source in sorted({r["source"] for r in rows}):
        mask = test & np.array([r["source"] == source for r in rows])
        if mask.any():
            result["per_source_test"][source] = {
                "baseline": classification_metrics(
                    labels[mask].tolist(), verified[mask].tolist(), 0.38
                ),
                "candidate": classification_metrics(
                    labels[mask].tolist(), probability[mask].tolist(), threshold
                ),
            }
    return result


def save_predictions(args, rows, raw, verified, probability, elapsed):
    predictions = [
        {
            "sha256": r["sha256"],
            "group": r["group"],
            "split": r["split"],
            "label": r["label"],
            "source": r["source"],
            "p": float(p),
            "q": float(q),
            "candidate": float(c),
            "latency_s": float(t),
        }
        for r, p, q, c, t in zip(rows, raw, verified, probability, elapsed, strict=True)
    ]
    (args.out / "predictions.jsonl").write_text(
        "\n".join(json.dumps(r) for r in predictions) + "\n"
    )


def _image_variant(row, label, variant, i):
    image = cv2.imread(row["path"])
    image = cv2.resize(image, (640, 360))
    if variant == "resized_control":
        return image, label
    if variant == "blur":
        image = cv2.GaussianBlur(image, (9, 9), 2)
    elif variant == "darken":
        image = (image * 0.35).astype(np.uint8)
    elif variant == "jpeg20":
        image = cv2.imdecode(
            cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 20])[1], 1
        )
    else:
        if label:
            return None
        rng = np.random.default_rng(i)
        for _ in range(16):
            pts = rng.integers([100, 100], [500, 320], (6, 2)).astype(np.int32)
            cv2.polylines(image, [pts], False, (210, 210, 210), 1, cv2.LINE_AA)
        label = 1
    return image, label


def stress_metrics(args, rows, labels, test, scorer, verifier, head, threshold, result):
    # Separate synthetic stress, never mixed into training or the headline real-data test score.
    selected = (
        np.flatnonzero(test & (labels == 0))[:16].tolist()
        + np.flatnonzero(test & (labels == 1))[:16].tolist()
    )
    for variant in ("resized_control", "blur", "darken", "jpeg20", "synthetic_strands"):
        ys = []
        qs = []
        cs = []
        for i in selected:
            pair = _image_variant(rows[i], int(labels[i]), variant, i)
            if pair is None:
                continue
            image, label = pair
            s = scorer.score_bgr(image)
            e = verifier.embed([image])
            ys.append(label)
            qs.append(s.q)
            cs.append(float(predict_logistic(head, e)[0]))
            folder = args.out / "stress" / variant
            folder.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(folder / f"{i}.jpg"), image)
        result["stress"][variant] = {
            "n": len(ys),
            "baseline": classification_metrics(ys, qs, 0.38),
            "candidate": classification_metrics(ys, cs, threshold),
            "synthetic_only": True,
        }
        print("stress", variant, "done", flush=True)


def save_result(args, result):
    test_result = result["splits"]["test"]["candidate"]
    base = result["splits"]["test"]["obico_clip"]
    result["promotion_rejection_reasons"] = [
        "Too few independent native failure episodes for automatic-pause certification",
        "No measured real-time sequence false alarms per print-hour",
        "No validated warping/under-extrusion classifier in this binary candidate",
    ]
    if (test_result["recall"] or 0) < (base["recall"] or 0):
        result["promotion_rejection_reasons"].append(
            "Held-out recall regresses against existing baseline"
        )
    if (test_result["fpr"] or 0) > (base["fpr"] or 0):
        result["promotion_rejection_reasons"].append(
            "Held-out false-positive rate regresses"
        )
    result["stress_note"] = (
        "Compare transformations with resized_control; source images are first resized to 640x360. Synthetic drawings are not real failures."
    )
    result["baseline_note"] = (
        "The frame baseline uses frozen cached Obico/CLIP scores from before runtime freshness/lighting changes; this is not an end-to-end production monitor score."
    )
    (args.out / "report.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2), flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    rows, audit, changes = prepare_dataset(args)
    features, raw, verified, elapsed, identity, verifier, scorer = extract_features(
        args, rows
    )
    head, probability, labels, train, val, test, threshold = fit_candidate(
        args, rows, features, identity
    )
    result = real_metrics(
        rows,
        audit,
        changes,
        identity,
        elapsed,
        labels,
        train,
        val,
        test,
        raw,
        verified,
        probability,
        threshold,
    )
    save_predictions(args, rows, raw, verified, probability, elapsed)
    stress_metrics(args, rows, labels, test, scorer, verifier, head, threshold, result)
    save_result(args, result)


if __name__ == "__main__":
    main()
