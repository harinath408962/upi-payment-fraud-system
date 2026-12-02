from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import TypedDict

import numpy as np

from app.core.config import settings
from app.services.fraud_ml_service import (
    FraudMLTrainingError,
    FraudModelArtifactError,
    PersistedFraudModel,
    feature_matrix_from_rows,
    flatten_fraud_feature_output,
    load_trusted_fraud_model,
)
from app.services.fraud_feature_service import TransactionFraudFeatures


class FraudPrediction(TypedDict):
    fraud_probability: float
    predicted_class: int
    risk_category: str
    model_name: str
    model_version: str
    prediction_timestamp: datetime
    is_synthetic_demonstration: bool
    probability_is_calibrated: bool
    disclaimer: str


class FraudPredictionFeatureError(ValueError):
    """Raised when feature-service output is missing or incompatible."""


@lru_cache(maxsize=8)
def _load_cached_model(
    model_version: str,
    _configured_artifact_dir: str,
) -> PersistedFraudModel:
    return load_trusted_fraud_model(model_version)


def clear_fraud_prediction_model_cache() -> None:
    """Invalidate loaded models after an administrative artifact change."""
    _load_cached_model.cache_clear()


def _risk_category(probability: float) -> str:
    """Map the uncalibrated score to display-only percentage buckets."""
    score = int(probability * 100)
    if score < 30:
        return "LOW"
    if score < 60:
        return "MEDIUM"
    if score < 80:
        return "HIGH"
    return "CRITICAL"


def predict_transaction_fraud(
    features: TransactionFraudFeatures,
    model_version: str,
) -> FraudPrediction:
    """Return an analytics-only prediction from one trusted model version."""
    loaded = _load_cached_model(
        model_version,
        str(Path(settings.FRAUD_MODEL_ARTIFACT_DIR).expanduser()),
    )
    metadata = loaded.metadata
    try:
        feature_row = flatten_fraud_feature_output(
            features,
            metadata.feature_columns,
            metadata.currency_codes,
        )
        matrix = feature_matrix_from_rows(
            [feature_row],
            metadata.feature_columns,
        )
    except FraudMLTrainingError as error:
        raise FraudPredictionFeatureError(str(error)) from error

    try:
        probabilities = loaded.model.predict_proba(matrix)
    except (ValueError, TypeError) as error:
        raise FraudPredictionFeatureError(
            "The feature row is incompatible with the persisted model"
        ) from error
    if (
        probabilities.shape != (1, 2)
        or not np.isfinite(probabilities).all()
        or np.any(probabilities < 0)
        or np.any(probabilities > 1)
    ):
        raise FraudModelArtifactError(
            "Persisted model returned invalid class probabilities"
        )

    fraud_probability = float(probabilities[0, 1])
    return {
        "fraud_probability": fraud_probability,
        "predicted_class": int(
            fraud_probability >= metadata.classification_threshold
        ),
        "risk_category": _risk_category(fraud_probability),
        "model_name": metadata.model_name,
        "model_version": metadata.model_version,
        "prediction_timestamp": datetime.now(timezone.utc),
        "is_synthetic_demonstration": True,
        "probability_is_calibrated": False,
        "disclaimer": metadata.synthetic_data_disclaimer,
    }
