"""Rank suspected water losses using gradient boosting and held-out precision."""
import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import average_precision_score, precision_score, recall_score
from sklearn.model_selection import train_test_split

from src.domain.numeric import binary_labels, matrix, number


FIELDS = ["night_flow", "pressure_drop", "soil_delta", "meter_age"]


def evaluate(rows, params):
    data = matrix(rows, FIELDS)
    labels = binary_labels(rows, "confirmed_loss")
    train, test = train_test_split(np.arange(len(rows)), test_size=0.28, stratify=labels, random_state=15)
    model = HistGradientBoostingClassifier(
        max_iter=params.iterations, max_leaf_nodes=9, min_samples_leaf=6, l2_regularization=0.2,
        monotonic_cst=[1, 1, 0, 0], class_weight="balanced", random_state=67, early_stopping=False,
    ).fit(data[train], labels[train])
    scores = model.predict_proba(data[test])[:, 1]
    flags = scores >= 0.55
    order = np.argsort(-scores, kind="stable")
    return {
        "metrics": {
            "average_precision": number(average_precision_score(labels[test], scores)),
            "inspection_precision": number(precision_score(labels[test], flags, zero_division=0)),
            "inspection_recall": number(recall_score(labels[test], flags, zero_division=0)),
        },
        "diagnostics": {"inspection_threshold": 0.55, "holdout_loss_count": int(labels[test].sum())},
        "records": [
            {"id": rows[test[i]]["id"], "loss_probability": number(scores[i]), "inspection_rank": rank,
             "confirmed_loss": int(labels[test[i]]), "review": bool(flags[i])}
            for rank, i in enumerate(order, 1)
        ],
    }
