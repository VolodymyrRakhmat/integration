"""Train the model, evaluate it on unseen data and persist the artifact."""

import json
from pathlib import Path

import joblib
from sklearn.metrics import mean_absolute_error, r2_score
from sklearn.model_selection import KFold, cross_validate, train_test_split

from .model import (
    CAT,
    NUM,
    TARGET,
    build_pipeline,
    load_training_data,
    train_model,
)


ARTIFACTS = (
    Path(__file__).resolve().parent.parent
    / "artifacts"
)

TEST_SIZE = 0.2
CV_FOLDS = 5
RANDOM_STATE = 42


def _report(label: str, y_true, y_pred) -> None:
    r2 = r2_score(y_true, y_pred)
    mae = mean_absolute_error(y_true, y_pred)
    print(f"[train] {label}: R2={r2:.4f}, MAE={mae:.0f} USD")


def main() -> None:
    """Evaluate on a hold-out set and CV, then persist the final model."""

    df = load_training_data()
    X, y = df[NUM + CAT], df[TARGET]

    # 1. Hold-out evaluation: fit on the train split only.
    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=TEST_SIZE, random_state=RANDOM_STATE
    )
    print(
        f"[train] rows: total={len(df)}, "
        f"train={len(X_train)}, test={len(X_test)}"
    )

    holdout = build_pipeline().fit(X_train, y_train)
    test_pred = holdout.predict(X_test)
    _report("train (in-sample)  ", y_train, holdout.predict(X_train))
    _report("test  (hold-out)   ", y_test, test_pred)

    # 2. Cross-validation as a more robust estimate. Shuffling prevents the
    #    row order of the CSV from influencing the folds.
    cv = cross_validate(
        build_pipeline(),
        X,
        y,
        cv=KFold(n_splits=CV_FOLDS, shuffle=True, random_state=RANDOM_STATE),
        scoring=("r2", "neg_mean_absolute_error"),
    )
    print(
        f"[train] {CV_FOLDS}-fold CV: "
        f"R2={cv['test_r2'].mean():.4f} (+/- {cv['test_r2'].std():.4f}), "
        f"MAE={-cv['test_neg_mean_absolute_error'].mean():.0f} USD"
    )

    # 3. Original (in-sample) metric of the full-data model, for comparison.
    #    The final served model is fitted on all data; the honest quality
    #    estimates are the hold-out and CV numbers above.
    model = train_model()
    _report("full-data in-sample", y, model.predict(X))

    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    artifact_path = ARTIFACTS / "model.pkl"
    joblib.dump(model, artifact_path)

    # 4. Keep the honest metrics next to the model artifact.
    metrics = {
        "holdout_r2": float(r2_score(y_test, test_pred)),
        "holdout_mae": float(mean_absolute_error(y_test, test_pred)),
        "cv_r2_mean": float(cv["test_r2"].mean()),
        "cv_r2_std": float(cv["test_r2"].std()),
        "cv_mae": float(-cv["test_neg_mean_absolute_error"].mean()),
    }
    (ARTIFACTS / "metrics.json").write_text(json.dumps(metrics, indent=2))

    print(f"[train] artifact persisted: {artifact_path}")


if __name__ == "__main__":
    main()
