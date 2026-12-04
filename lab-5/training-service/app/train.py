"""Training service: tracking, hyperparameter search and model registration.

Workflow (all runs belong to the MLflow experiment ``house-price``):

1. baseline run  - the Ridge model of Practices 1-3, evaluated on the same
                   hold-out split as the XGBoost model (fair comparison);
2. search run    - Optuna study, one nested child run per trial (5-fold CV);
3. final run     - XGBoost with the best parameters: metrics, signature,
                   dataset input, descriptive statistics, reference data;
                   registered as a new version of ``house-price`` and
                   promoted with the ``prod`` alias.
"""

import logging
import os
import tempfile
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import mlflow
import mlflow.data
import numpy as np
import optuna
import pandas as pd
from mlflow import MlflowClient
from mlflow.models import infer_signature
from sklearn.compose import ColumnTransformer, TransformedTargetRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.metrics import (
    mean_absolute_error,
    mean_absolute_percentage_error,
    r2_score,
    root_mean_squared_error,
)
from sklearn.model_selection import cross_val_score, train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from xgboost import XGBRegressor

logging.basicConfig(level=logging.INFO, format="[train] %(message)s")
log = logging.getLogger("train")
optuna.logging.set_verbosity(optuna.logging.WARNING)

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "ames_train.csv"

NUMERIC = ["GrLivArea", "TotalBsmtSF", "GarageArea", "YearBuilt", "OverallQual"]
CATEGORICAL = ["MSZoning"]
FEATURES = NUMERIC + CATEGORICAL
TARGET = "SalePrice"

# Column names used by the spaced Ames CSV variant.
CSV_COLUMNS = {
    "Gr Liv Area": "GrLivArea",
    "Total Bsmt SF": "TotalBsmtSF",
    "Garage Area": "GarageArea",
    "Year Built": "YearBuilt",
    "Overall Qual": "OverallQual",
    "MS Zoning": "MSZoning",
}

SEED = 42
TEST_SIZE = 0.2
N_TRIALS = int(os.getenv("OPTUNA_TRIALS", "25"))
CV_FOLDS = 5
MODEL_NAME = os.getenv("MODEL_NAME", "house-price")
ALIAS = os.getenv("MODEL_ALIAS", "prod")
EXPERIMENT = os.getenv("MLFLOW_EXPERIMENT_NAME", "house-price")


def load_data() -> pd.DataFrame:
    df = pd.read_csv(DATA_PATH)
    df.columns = df.columns.str.strip()
    df = df.rename(columns=CSV_COLUMNS)
    missing = set(FEATURES + [TARGET]) - set(df.columns)
    if missing:
        raise ValueError(f"Dataset is missing columns: {sorted(missing)}")
    df = df[FEATURES + [TARGET]].dropna(subset=[TARGET]).reset_index(drop=True)
    # One numeric type for the whole contract (the model signature).
    df[NUMERIC] = df[NUMERIC].astype("float64")
    return df


def build_baseline() -> Pipeline:
    """The Ridge model of Practices 1-3."""
    prep = ColumnTransformer(
        [
            (
                "num",
                Pipeline(
                    [
                        ("imputer", SimpleImputer(strategy="median")),
                        ("scaler", StandardScaler()),
                    ]
                ),
                NUMERIC,
            ),
            (
                "cat",
                Pipeline(
                    [
                        ("imputer", SimpleImputer(strategy="most_frequent")),
                        ("onehot", OneHotEncoder(handle_unknown="ignore")),
                    ]
                ),
                CATEGORICAL,
            ),
        ]
    )
    return Pipeline([("preprocess", prep), ("regressor", Ridge(alpha=1.0))])


def build_model(params: dict) -> Pipeline:
    """XGBoost pipeline; the log1p target transform is part of the artifact."""
    prep = ColumnTransformer(
        [
            ("num", SimpleImputer(strategy="median"), NUMERIC),
            ("cat", OneHotEncoder(handle_unknown="ignore"), CATEGORICAL),
        ]
    )
    return Pipeline(
        [
            ("prep", prep),
            (
                "model",
                TransformedTargetRegressor(
                    regressor=XGBRegressor(
                        **params, random_state=SEED, n_jobs=2
                    ),
                    func=np.log1p,  # training in the log scale
                    inverse_func=np.expm1,  # predictions returned in dollars
                ),
            ),
        ]
    )


def evaluate(model, X, y) -> dict:
    pred = model.predict(X)
    return {
        "holdout_r2": r2_score(y, pred),
        "holdout_mae": mean_absolute_error(y, pred),
        "holdout_rmse": root_mean_squared_error(y, pred),
        "holdout_mape": mean_absolute_percentage_error(y, pred),
    }


def describe_data(df: pd.DataFrame) -> dict:
    """Descriptive statistics that travel with the model version."""
    y = df[TARGET]
    return {
        "n_rows": int(len(df)),
        "n_features": len(FEATURES),
        "missing_fraction": {
            c: float(df[c].isna().mean()) for c in FEATURES + [TARGET]
        },
        "numeric": {
            c: {
                k: float(v)
                for k, v in df[c].describe().items()
            }
            for c in NUMERIC + [TARGET]
        },
        "categorical": {
            c: {str(k): int(v) for k, v in df[c].value_counts().items()}
            for c in CATEGORICAL
        },
        "target": {
            "skew_raw": float(y.skew()),
            "skew_log1p": float(np.log1p(y).skew()),
        },
    }


def target_figure(y: pd.Series):
    fig, axes = plt.subplots(1, 2, figsize=(10, 4))
    axes[0].hist(y, bins=50, color="#4c78a8")
    axes[0].set_title(f"SalePrice (skew = {y.skew():.2f})")
    axes[1].hist(np.log1p(y), bins=50, color="#59a14f")
    axes[1].set_title(f"log1p(SalePrice) (skew = {np.log1p(y).skew():.2f})")
    fig.tight_layout()
    return fig


def log_data_artifacts(df: pd.DataFrame) -> None:
    """Dataset input, descriptive statistics, figure and reference data.

    Logged for every model run: they travel with the model version, so any
    registered version can be served and monitored.
    """
    dataset = mlflow.data.from_pandas(
        df, source=str(DATA_PATH), targets=TARGET, name="ames_train"
    )
    mlflow.log_input(dataset, context="train")
    log.info("dataset digest: %s", dataset.digest)

    stats = describe_data(df)
    mlflow.log_dict(stats, "data_stats.json")
    mlflow.log_metrics(
        {
            "n_rows": stats["n_rows"],
            "target_skew_raw": stats["target"]["skew_raw"],
            "target_skew_log1p": stats["target"]["skew_log1p"],
        }
    )
    fig = target_figure(df[TARGET])
    mlflow.log_figure(fig, "target_distributions.png")
    plt.close(fig)
    with tempfile.TemporaryDirectory() as tmp:
        ref = Path(tmp) / "reference_data.parquet"
        df[FEATURES].to_parquet(ref, index=False)
        mlflow.log_artifact(str(ref))


def run_baseline(X_train, X_test, y_train, y_test, train_df) -> None:
    with mlflow.start_run(run_name="ridge-baseline") as run:
        model = build_baseline().fit(X_train, y_train)
        log_data_artifacts(train_df)
        mlflow.log_params(
            {"model": "ridge", "alpha": 1.0, "random_state": SEED,
             "test_size": TEST_SIZE}
        )
        metrics = evaluate(model, X_test, y_test)
        mlflow.log_metrics(metrics)
        signature = infer_signature(X_train, model.predict(X_train))
        mlflow.sklearn.log_model(
            model,
            name="model",
            signature=signature,
            serialization_format=mlflow.sklearn.SERIALIZATION_FORMAT_CLOUDPICKLE,
        )
        # Registered only once (the first training run): version 1 is the
        # Ridge baseline that later serves as the rollback target.
        if MlflowClient().search_model_versions(f"name='{MODEL_NAME}'"):
            note = "not registered again"
        else:
            version = mlflow.register_model(
                f"runs:/{run.info.run_id}/model", MODEL_NAME
            )
            note = f"registered as version {version.version}"
        log.info(
            "baseline Ridge: R2=%.4f MAE=%.0f RMSE=%.0f MAPE=%.4f (%s)",
            metrics["holdout_r2"], metrics["holdout_mae"],
            metrics["holdout_rmse"], metrics["holdout_mape"], note,
        )


def run_search(X_train, y_train) -> dict:
    """Optuna search: a parent run with one nested child run per trial."""
    with mlflow.start_run(run_name="optuna-search") as parent:

        def objective(trial: optuna.Trial) -> float:
            params = {
                "n_estimators": trial.suggest_int("n_estimators", 200, 1000),
                "max_depth": trial.suggest_int("max_depth", 2, 8),
                "learning_rate": trial.suggest_float(
                    "learning_rate", 0.01, 0.3, log=True
                ),
                "subsample": trial.suggest_float("subsample", 0.6, 1.0),
                "colsample_bytree": trial.suggest_float(
                    "colsample_bytree", 0.6, 1.0
                ),
                "reg_lambda": trial.suggest_float("reg_lambda", 0.0, 10.0),
            }
            with mlflow.start_run(
                run_name=f"trial-{trial.number}", nested=True
            ):
                mlflow.log_params(params)
                cv_r2 = cross_val_score(
                    build_model(params),
                    X_train,
                    y_train,
                    cv=CV_FOLDS,
                    scoring="r2",
                ).mean()
                mlflow.log_metric("cv_r2", cv_r2)
            return cv_r2

        study = optuna.create_study(
            direction="maximize",
            sampler=optuna.samplers.TPESampler(seed=SEED),
        )
        study.optimize(objective, n_trials=N_TRIALS)

        mlflow.log_params({"n_trials": N_TRIALS, "cv_folds": CV_FOLDS,
                           "sampler": "TPE", "seed": SEED})
        mlflow.log_metric("best_cv_r2", study.best_value)
        mlflow.log_dict(study.best_params, "best_params.json")
        log.info(
            "optuna: %d trials, best cv_r2=%.4f params=%s",
            len(study.trials), study.best_value, study.best_params,
        )
        return study.best_params


def run_final(params, df, X_train, X_test, y_train, y_test) -> str:
    with mlflow.start_run(run_name="xgboost-final") as run:
        log_data_artifacts(df)

        final_model = build_model(params)
        final_model.fit(X_train, y_train)

        mlflow.log_params(params)
        mlflow.log_params({"model": "xgboost", "random_state": SEED,
                           "test_size": TEST_SIZE})
        metrics = evaluate(final_model, X_test, y_test)
        mlflow.log_metrics(metrics)

        signature = infer_signature(X_train, final_model.predict(X_train))
        mlflow.sklearn.log_model(
            final_model,
            name="model",
            signature=signature,
            # numpy ufuncs of the target transform are not skops-trusted
            serialization_format=mlflow.sklearn.SERIALIZATION_FORMAT_CLOUDPICKLE,
        )
        version = mlflow.register_model(
            f"runs:/{run.info.run_id}/model", MODEL_NAME
        )
        MlflowClient().set_registered_model_alias(
            MODEL_NAME, ALIAS, version.version
        )
        log.info(
            "xgboost final: R2=%.4f MAE=%.0f RMSE=%.0f MAPE=%.4f",
            metrics["holdout_r2"], metrics["holdout_mae"],
            metrics["holdout_rmse"], metrics["holdout_mape"],
        )
        log.info(
            "registered %s version %s, alias @%s set",
            MODEL_NAME, version.version, ALIAS,
        )
        return version.version


def main() -> None:
    mlflow.set_experiment(EXPERIMENT)

    df = load_data()
    X, y = df[FEATURES], df[TARGET]
    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=TEST_SIZE, random_state=SEED
    )
    log.info(
        "rows: total=%d train=%d test=%d", len(df), len(X_train), len(X_test)
    )

    run_baseline(X_train, X_test, y_train, y_test, df)
    best = run_search(X_train, y_train)
    run_final(best, df, X_train, X_test, y_train, y_test)


if __name__ == "__main__":
    main()
