from __future__ import annotations
import math
import pytest
from printer_ops import vision_benchmark as b


def test_split_audit_refuses_shared_prints_even_with_different_pixels() -> None:
    rows = [
        {"group": "one", "split": "train", "sha256": "a", "source": "camera"},
        {"group": "one", "split": "test", "sha256": "b", "source": "camera"},
    ]
    with pytest.raises(ValueError, match="group"):
        b.audit_splits(rows)


def test_split_audit_refuses_exact_image_leakage_between_different_groups() -> None:
    rows = [
        {"group": "one", "split": "train", "sha256": "a", "source": "camera"},
        {"group": "two", "split": "test", "sha256": "a", "source": "camera"},
    ]
    with pytest.raises(ValueError, match="image"):
        b.audit_splits(rows)


def test_threshold_is_chosen_on_validation_not_test() -> None:
    assert b.select_threshold(
        [0, 0, 1, 1], [0.1, 0.2, 0.3, 0.9], max_fpr=0
    ) == pytest.approx(math.nextafter(0.2, math.inf))


def test_missing_predictions_are_missed_positives_not_silently_dropped() -> None:
    m = b.classification_metrics([1, 1, 0, 0], [0.9, None, 0.8, 0.1], 0.5)
    assert (m["tp"], m["fn"], m["fp"], m["tn"]) == (1, 1, 1, 1)
    assert m["recall"] == 0.5 and m["coverage"] == 0.75


def test_zero_false_positives_on_tiny_set_is_not_zero_population_risk() -> None:
    m = b.classification_metrics([0] * 10, [0.0] * 10, 0.5)
    assert m["fpr"] == 0 and m["fpr_interval95"][1] > 0.20


def test_empty_class_denominators_are_unknown() -> None:
    m = b.classification_metrics([1, 1], [0.9, 0.1], 0.5)
    assert m["fpr"] is None and m["fpr_interval95"] is None


@pytest.mark.parametrize("score", [float("nan"), float("inf"), None])
def test_unusable_predictions_are_not_healthy(score: float | None) -> None:
    m = b.classification_metrics([1], [score], 0.5)
    assert m["fn"] == 1 and m["unavailable"] == 1


def test_event_metric_counts_episodes_and_unobserved_failures() -> None:
    rows = [{"time": i * 10.0, "failure": i >= 4, "alarm": i >= 6} for i in range(10)]
    m = b.sequence_metrics(rows)
    assert m["events"] == 1 and m["detected_events"] == 1 and m["delays_s"] == [20.0]
    assert m["false_alarm_episodes"] == 0


def test_single_photo_cannot_claim_false_alarms_per_hour() -> None:
    m = b.sequence_metrics([{"time": 0.0, "failure": False, "alarm": False}])
    assert m["false_alarms_per_healthy_hour"] is None


def test_train_head_separates_simple_features() -> None:
    import numpy as np

    x = np.array([[-2.0, 0.0], [-1.0, 0.0], [1.0, 0.0], [2.0, 0.0]])
    model = b.fit_logistic(x, np.array([0, 0, 1, 1]))
    pred = b.predict_logistic(model, x)
    assert pred[0] < 0.3 and pred[-1] > 0.7
